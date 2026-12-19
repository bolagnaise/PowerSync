"""
EV Charging Session Tracking.

Tracks charging sessions with detailed energy, cost, and source breakdown.
Supports solar surplus vs grid charging attribution.
"""

import asyncio
import logging
import uuid
import json
import statistics
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Callable

from homeassistant.util import dt as dt_util
from enum import Enum
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def _parse_aware(s: str) -> datetime:
    """Parse an ISO timestamp and return a tz-aware datetime in HA's local tz.

    Handles three formats produced by past and current versions:
      - aware with offset (current): ``2026-04-30T22:57:34+09:30``
      - aware with Z (legacy UTC): ``2026-04-30T13:27:34Z``
      - naive (legacy pre-tz-fix): ``2026-04-30T13:27:34`` — assumed HA-local
    """
    parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return parsed


class ChargingSource(Enum):
    """Source of charging energy."""
    SOLAR_SURPLUS = "solar_surplus"
    GRID_OFFPEAK = "grid_offpeak"
    GRID_PEAK = "grid_peak"
    MIXED = "mixed"


def _reading_source(is_solar: bool | None) -> str:
    if is_solar is None:
        return ChargingSource.MIXED.value
    return ChargingSource.SOLAR_SURPLUS.value if is_solar else ChargingSource.GRID_PEAK.value


@dataclass
class ChargingSegment:
    """A continuous charging segment with consistent source."""
    start_time: str  # ISO format
    end_time: Optional[str] = None
    source: str = "solar_surplus"  # ChargingSource value
    energy_kwh: float = 0.0
    avg_power_kw: float = 0.0
    avg_amps: int = 0
    solar_power_kwh: float = 0.0
    grid_power_kwh: float = 0.0
    cost_cents: float = 0.0
    savings_cents: float = 0.0  # vs grid charging

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ChargingSegment":
        """Create from dictionary."""
        return cls(**data)


@dataclass
class ChargingSession:
    """A complete EV charging session from start to stop."""
    id: str
    vehicle_id: str
    start_time: str  # ISO format
    end_time: Optional[str] = None

    # Energy tracking
    total_energy_kwh: float = 0.0
    solar_energy_kwh: float = 0.0
    grid_energy_kwh: float = 0.0
    solar_percentage: float = 0.0

    # Cost tracking
    total_cost_cents: float = 0.0
    grid_cost_avoided_cents: float = 0.0  # What it would have cost at grid rates
    export_revenue_lost_cents: float = 0.0  # FiT we didn't get
    net_savings_cents: float = 0.0

    # Vehicle state
    start_soc: Optional[int] = None
    end_soc: Optional[int] = None
    target_soc: Optional[int] = None

    # Session metadata
    mode: str = "solar_surplus"  # or "battery_target", "scheduled", "boost"
    completed: bool = False
    stopped_reason: Optional[str] = None  # "target_reached", "unplugged", "manual", "time_window"

    # Detailed segments
    segments: List[ChargingSegment] = field(default_factory=list)

    # Timestamp of last reading for elapsed time calculation
    last_reading_time: Optional[str] = None

    # Vehicle attribution for charger-metered sessions.  ``vehicle_id`` stays
    # the active-session key (``ocpp_<charger>`` for OCPP); these record which
    # car the energy belongs to.  ``id_tag_last4`` never holds the full tag.
    charger_id: Optional[str] = None
    attributed_vehicle_id: Optional[str] = None
    attribution_source: Optional[str] = None
    id_tag_last4: Optional[str] = None
    # Set on a PowerSync-owned session whose energy is metered by a separate
    # charger-poll session (e.g. a Tesla profile on an OCPP charger).
    metered_by_session_id: Optional[str] = None

    # Running totals for segment tracking
    _current_segment_start: Optional[str] = field(default=None, repr=False)
    _current_segment_source: Optional[str] = field(default=None, repr=False)
    _current_segment_readings: List[dict] = field(default_factory=list, repr=False)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        data = {
            "id": self.id,
            "vehicle_id": self.vehicle_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "total_energy_kwh": self.total_energy_kwh,
            "solar_energy_kwh": self.solar_energy_kwh,
            "grid_energy_kwh": self.grid_energy_kwh,
            "solar_percentage": self.solar_percentage,
            "total_cost_cents": self.total_cost_cents,
            "grid_cost_avoided_cents": self.grid_cost_avoided_cents,
            "export_revenue_lost_cents": self.export_revenue_lost_cents,
            "net_savings_cents": self.net_savings_cents,
            "start_soc": self.start_soc,
            "end_soc": self.end_soc,
            "target_soc": self.target_soc,
            "mode": self.mode,
            "completed": self.completed,
            "stopped_reason": self.stopped_reason,
            "last_reading_time": self.last_reading_time,
            "charger_id": self.charger_id,
            "attributed_vehicle_id": self.attributed_vehicle_id,
            "attribution_source": self.attribution_source,
            "id_tag_last4": self.id_tag_last4,
            "metered_by_session_id": self.metered_by_session_id,
            "effective_vehicle_id": self.effective_vehicle_id,
            "segments": [s.to_dict() if isinstance(s, ChargingSegment) else s for s in self.segments],
        }
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "ChargingSession":
        """Create from dictionary."""
        segments = [
            ChargingSegment.from_dict(s) if isinstance(s, dict) else s
            for s in data.get("segments", [])
        ]
        return cls(
            id=data["id"],
            vehicle_id=data["vehicle_id"],
            start_time=data["start_time"],
            end_time=data.get("end_time"),
            total_energy_kwh=data.get("total_energy_kwh", 0.0),
            solar_energy_kwh=data.get("solar_energy_kwh", 0.0),
            grid_energy_kwh=data.get("grid_energy_kwh", 0.0),
            solar_percentage=data.get("solar_percentage", 0.0),
            total_cost_cents=data.get("total_cost_cents", 0.0),
            grid_cost_avoided_cents=data.get("grid_cost_avoided_cents", 0.0),
            export_revenue_lost_cents=data.get("export_revenue_lost_cents", 0.0),
            net_savings_cents=data.get("net_savings_cents", 0.0),
            start_soc=data.get("start_soc"),
            end_soc=data.get("end_soc"),
            target_soc=data.get("target_soc"),
            mode=data.get("mode", "solar_surplus"),
            completed=data.get("completed", False),
            stopped_reason=data.get("stopped_reason"),
            last_reading_time=data.get("last_reading_time"),
            charger_id=data.get("charger_id"),
            attributed_vehicle_id=data.get("attributed_vehicle_id"),
            attribution_source=data.get("attribution_source"),
            id_tag_last4=data.get("id_tag_last4"),
            metered_by_session_id=data.get("metered_by_session_id"),
            segments=segments,
        )

    @property
    def effective_vehicle_id(self) -> str:
        """Return the vehicle this session's energy belongs to.

        A charger-metered session that no source could attribute reports
        ``"unassigned"`` rather than the charger key, so per-vehicle totals
        never present a charger as a car.
        """
        if self.attributed_vehicle_id:
            return self.attributed_vehicle_id
        if self.charger_id and self.attribution_source:
            return "unassigned"
        return self.vehicle_id

    def set_attribution(
        self,
        vehicle_id: Optional[str],
        source: str,
        id_tag_last4: Optional[str] = None,
    ) -> bool:
        """Apply attribution unless a final source already owns the session."""
        if self.attribution_source in ("rfid", "manual") and source not in ("manual",):
            return False
        changed = (
            self.attributed_vehicle_id != vehicle_id
            or self.attribution_source != source
            or (id_tag_last4 and self.id_tag_last4 != id_tag_last4)
        )
        self.attributed_vehicle_id = vehicle_id
        self.attribution_source = source
        if id_tag_last4:
            self.id_tag_last4 = id_tag_last4
        return bool(changed)

    @property
    def duration_minutes(self) -> float:
        """Calculate session duration in minutes."""
        try:
            if not self.end_time:
                end = dt_util.now()
            else:
                end = _parse_aware(self.end_time)
            start = _parse_aware(self.start_time)
            return (end - start).total_seconds() / 60
        except (ValueError, TypeError):
            return 0.0

    def start_segment(self, source: str) -> None:
        """Start a new charging segment."""
        # Close any existing segment first
        if self._current_segment_start:
            self.end_segment()

        self._current_segment_start = dt_util.now().isoformat()
        self._current_segment_source = source
        self._current_segment_readings = []

    def add_reading(
        self,
        power_kw: float,
        amps: int,
        is_solar: bool | None,
        import_price_cents: float,
        export_price_cents: float,
        source_split: tuple[float, float] | None = None,
    ) -> None:
        """Add a power reading to the current segment.

        Args:
            power_kw: Current charging power in kW
            amps: Current charging amps
            is_solar: True for solar, False for grid, None for mixed or unknown
            import_price_cents: Grid import price in cents/kWh
            export_price_cents: Feed-in tariff in cents/kWh
            source_split: Metered (grid, solar) shares of this reading; when
                given, each share is priced separately and the rest is unpriced
        """
        # Clamp negative power values (sensor glitches)
        power_kw = max(0.0, power_kw)

        if not self._current_segment_start:
            # Auto-start a segment
            source = _reading_source(is_solar)
            self.start_segment(source)

        # Calculate elapsed time from last reading
        now = dt_util.now()
        if self.last_reading_time:
            try:
                last = _parse_aware(self.last_reading_time)
                interval_seconds = (now - last).total_seconds()
                # Cap at 120s to avoid huge energy spikes from delayed readings
                interval_seconds = min(interval_seconds, 120.0)
            except (ValueError, TypeError):
                interval_seconds = 30.0
        else:
            # First reading — default to 30s
            interval_seconds = 30.0
        self.last_reading_time = now.isoformat()

        # Calculate energy for this interval
        energy_kwh = (power_kw * interval_seconds) / 3600

        # Determine cost and savings
        if source_split is not None:
            grid_share = min(max(float(source_split[0]), 0.0), 1.0)
            solar_share = min(max(float(source_split[1]), 0.0), 1.0 - grid_share)
            grid_kwh = energy_kwh * grid_share
            solar_kwh = energy_kwh * solar_share
            cost_cents = grid_kwh * import_price_cents + solar_kwh * export_price_cents
            savings_cents = solar_kwh * import_price_cents
        elif is_solar:
            # Using solar surplus - cost is the FiT we're not getting
            cost_cents = energy_kwh * export_price_cents
            # Savings is what we would have paid for grid
            savings_cents = energy_kwh * import_price_cents
            solar_kwh = energy_kwh
            grid_kwh = 0.0
        elif is_solar is False:
            # Using grid power
            cost_cents = energy_kwh * import_price_cents
            savings_cents = 0.0
            solar_kwh = 0.0
            grid_kwh = energy_kwh
        else:
            # Count charging energy without inventing its source or cost.
            cost_cents = savings_cents = solar_kwh = grid_kwh = 0.0

        # Store reading for segment aggregation
        self._current_segment_readings.append({
            "timestamp": dt_util.now().isoformat(),
            "power_kw": power_kw,
            "amps": amps,
            "energy_kwh": energy_kwh,
            "solar_kwh": solar_kwh,
            "grid_kwh": grid_kwh,
            "cost_cents": cost_cents,
            "savings_cents": savings_cents,
        })

        # Update session totals
        self.total_energy_kwh += energy_kwh
        self.solar_energy_kwh += solar_kwh
        self.grid_energy_kwh += grid_kwh
        self.total_cost_cents += cost_cents

        # Cost avoided is grid price for solar energy used
        if solar_kwh:
            self.grid_cost_avoided_cents += solar_kwh * import_price_cents
            self.export_revenue_lost_cents += solar_kwh * export_price_cents

        # Update solar percentage
        if self.total_energy_kwh > 0:
            self.solar_percentage = (self.solar_energy_kwh / self.total_energy_kwh) * 100

        # Calculate net savings
        self.net_savings_cents = self.grid_cost_avoided_cents - self.export_revenue_lost_cents

    def end_segment(self) -> Optional[ChargingSegment]:
        """End the current segment and return it."""
        if not self._current_segment_start or not self._current_segment_readings:
            return None

        readings = self._current_segment_readings

        # Aggregate readings into segment
        segment = ChargingSegment(
            start_time=self._current_segment_start,
            end_time=dt_util.now().isoformat(),
            source=self._current_segment_source or ChargingSource.MIXED.value,
            energy_kwh=sum(r["energy_kwh"] for r in readings),
            avg_power_kw=statistics.mean(r["power_kw"] for r in readings) if readings else 0,
            avg_amps=int(statistics.mean(r["amps"] for r in readings)) if readings else 0,
            solar_power_kwh=sum(r["solar_kwh"] for r in readings),
            grid_power_kwh=sum(r["grid_kwh"] for r in readings),
            cost_cents=sum(r["cost_cents"] for r in readings),
            savings_cents=sum(r["savings_cents"] for r in readings),
        )

        self.segments.append(segment)

        # Reset segment tracking
        self._current_segment_start = None
        self._current_segment_source = None
        self._current_segment_readings = []

        return segment


class ChargingSessionManager:
    """Manages charging sessions and calculates statistics."""

    def __init__(self, hass, storage_path: Optional[Path] = None):
        """Initialize the session manager.

        Args:
            hass: Home Assistant instance
            storage_path: Path to store session data (default: HA config dir)
        """
        self.hass = hass
        self.active_sessions: Dict[str, ChargingSession] = {}
        self._storage_path = storage_path
        self._session_lock = asyncio.Lock()

        # Load existing sessions on init
        self._sessions_cache: List[ChargingSession] = []
        self._cache_loaded = False
        self._last_cleanup_time: float = 0

    @property
    def storage_path(self) -> Path:
        """Get the storage path for session data."""
        if self._storage_path:
            return self._storage_path
        # Default to HA config directory
        return Path(self.hass.config.config_dir) / "power_sync_ev_sessions.json"

    async def _load_sessions(self) -> None:
        """Load sessions from storage."""
        if self._cache_loaded:
            return

        try:
            if self.storage_path.exists():
                def _read_file():
                    with open(self.storage_path, "r") as f:
                        return json.load(f)

                data = await self.hass.async_add_executor_job(_read_file)
                self._sessions_cache = [
                    ChargingSession.from_dict(s) for s in data.get("sessions", [])
                ]
                _LOGGER.info(f"Loaded {len(self._sessions_cache)} charging sessions from storage")
            self._cache_loaded = True
        except Exception as e:
            _LOGGER.error(f"Failed to load sessions from storage: {e}")
            self._sessions_cache = []
            self._cache_loaded = True

    async def _save_sessions(self) -> None:
        """Save sessions to storage."""
        try:
            # Keep last 365 days of sessions
            cutoff = dt_util.now() - timedelta(days=365)
            cutoff_str = cutoff.isoformat()

            sessions_to_save = [
                s for s in self._sessions_cache
                if s.start_time >= cutoff_str
            ]

            def _write_file():
                data = {"sessions": [s.to_dict() for s in sessions_to_save]}
                with open(self.storage_path, "w") as f:
                    json.dump(data, f, indent=2)

            await self.hass.async_add_executor_job(_write_file)
            _LOGGER.debug(f"Saved {len(sessions_to_save)} charging sessions to storage")
        except Exception as e:
            _LOGGER.error(f"Failed to save sessions to storage: {e}")

    async def start_session(
        self,
        vehicle_id: str,
        mode: str,
        start_soc: Optional[int] = None,
        target_soc: Optional[int] = None,
        *,
        session_id: Optional[str] = None,
        still_current: Optional[Callable[[], bool]] = None,
        charger_id: Optional[str] = None,
        attributed_vehicle_id: Optional[str] = None,
        attribution_source: Optional[str] = None,
        id_tag_last4: Optional[str] = None,
    ) -> Optional[ChargingSession]:
        """Start a new charging session.

        Args:
            vehicle_id: Vehicle identifier
            mode: Charging mode (solar_surplus, battery_target, scheduled, boost)
            start_soc: Starting state of charge (%)
            target_soc: Target state of charge (%)

        Returns:
            New ChargingSession instance
        """
        async with self._session_lock:
            await self._load_sessions()

            if still_current is not None and not still_current():
                return None

            # End any existing session for this vehicle
            if vehicle_id in self.active_sessions:
                await self._end_session_unlocked(vehicle_id, "new_session_started")
                if still_current is not None and not still_current():
                    return None

            session = ChargingSession(
                id=session_id or str(uuid.uuid4()),
                vehicle_id=vehicle_id,
                start_time=dt_util.now().isoformat(),
                mode=mode,
                start_soc=start_soc,
                target_soc=target_soc,
                charger_id=charger_id,
                attributed_vehicle_id=attributed_vehicle_id,
                attribution_source=attribution_source,
                id_tag_last4=id_tag_last4,
            )

            self.active_sessions[vehicle_id] = session
            _LOGGER.info(f"Started charging session {session.id} for {vehicle_id} (mode={mode})")

            return session

    async def update_session(
        self,
        vehicle_id: str,
        power_kw: float,
        amps: int,
        is_solar: bool | None,
        import_price_cents: float = 30.0,
        export_price_cents: float = 8.0,
        battery_soc: Optional[int] = None,
        source_split: tuple[float, float] | None = None,
    ) -> Optional[ChargingSession]:
        """Update session with new power reading.

        Called periodically (every 30s) during charging.

        Args:
            vehicle_id: Vehicle identifier
            power_kw: Current charging power in kW
            amps: Current charging amps
            is_solar: True for solar, False for grid, None for mixed or unknown
            import_price_cents: Grid import price (cents/kWh)
            export_price_cents: Feed-in tariff (cents/kWh)
            battery_soc: Current battery SoC (if available)
            source_split: Metered (grid, solar) shares of this reading

        Returns:
            Updated session or None if no active session
        """
        session = self.active_sessions.get(vehicle_id)
        if not session:
            return None

        # Determine source from is_solar flag
        source = _reading_source(is_solar)

        # Check if source changed - if so, end current segment and start new one
        if session._current_segment_source and session._current_segment_source != source:
            session.end_segment()
            session.start_segment(source)
        elif not session._current_segment_start:
            session.start_segment(source)

        # Add the reading
        session.add_reading(
            power_kw=power_kw,
            amps=amps,
            is_solar=is_solar,
            import_price_cents=import_price_cents,
            export_price_cents=export_price_cents,
            source_split=source_split,
        )

        return session

    async def end_session(
        self,
        vehicle_id: str,
        reason: str,
        end_soc: Optional[int] = None,
        expected_session_id: Optional[str] = None,
    ) -> Optional[ChargingSession]:
        """End a charging session and persist to storage.

        Args:
            vehicle_id: Vehicle identifier
            reason: Why the session ended
            end_soc: Ending state of charge (%)
            expected_session_id: If provided, end only this exact active
                session.  A replacement session is left untouched.

        Returns:
            Completed session or None if no active session
        """
        async with self._session_lock:
            if expected_session_id is not None:
                current = self.active_sessions.get(vehicle_id)
                if current is None or current.id != expected_session_id:
                    return None
            return await self._end_session_unlocked(vehicle_id, reason, end_soc)

    async def _end_session_unlocked(
        self,
        vehicle_id: str,
        reason: str,
        end_soc: Optional[int] = None,
    ) -> Optional[ChargingSession]:
        """End a charging session (caller must hold _session_lock)."""
        session = self.active_sessions.pop(vehicle_id, None)
        if not session:
            return None

        # End any active segment
        session.end_segment()

        # Finalize session
        session.end_time = dt_util.now().isoformat()
        session.completed = True
        session.stopped_reason = reason
        session.end_soc = end_soc

        # Add to cache and save
        self._sessions_cache.append(session)
        await self._save_sessions()

        _LOGGER.info(
            f"Ended charging session {session.id}: "
            f"{session.total_energy_kwh:.2f} kWh "
            f"({session.solar_percentage:.0f}% solar), "
            f"cost=${session.total_cost_cents/100:.2f}, "
            f"saved=${session.net_savings_cents/100:.2f}"
        )

        return session

    async def cleanup_stale_sessions(self, timeout_minutes: int = 30) -> list[str]:
        """End sessions that haven't received an update in timeout_minutes.

        Throttled to run at most once every 5 minutes to avoid overhead.
        """
        import time as _time

        now_mono = _time.monotonic()
        if now_mono - self._last_cleanup_time < 300:  # 5 min throttle
            return []
        self._last_cleanup_time = now_mono

        now = dt_util.now()
        stale: list[str] = []
        for vehicle_id, session in list(self.active_sessions.items()):
            last_time_str = session.last_reading_time or session.start_time
            if last_time_str:
                try:
                    last = _parse_aware(last_time_str)
                    if (now - last).total_seconds() >= timeout_minutes * 60:
                        stale.append(vehicle_id)
                except (ValueError, TypeError):
                    pass
        for vehicle_id in stale:
            _LOGGER.warning(
                "EV session for %s stale (>%d min since last update) — auto-ending",
                vehicle_id,
                timeout_minutes,
            )
            await self.end_session(vehicle_id, reason="stale_timeout")
        return stale

    async def get_active_session(self, vehicle_id: str) -> Optional[ChargingSession]:
        """Get the active session for a vehicle."""
        return self.active_sessions.get(vehicle_id)

    async def get_session_history(
        self,
        vehicle_id: Optional[str] = None,
        days: int = 30,
        limit: int = 100,
    ) -> List[ChargingSession]:
        """Get historical charging sessions.

        Args:
            vehicle_id: Filter by vehicle (None for all)
            days: Number of days to look back
            limit: Maximum sessions to return

        Returns:
            List of completed sessions, newest first
        """
        await self._load_sessions()

        cutoff = dt_util.now() - timedelta(days=days)
        cutoff_str = cutoff.isoformat()

        sessions = [
            s for s in self._sessions_cache
            if s.completed and s.start_time >= cutoff_str
            and not _is_metered_elsewhere(s)
            and (
                vehicle_id is None
                or s.effective_vehicle_id == vehicle_id
                or s.vehicle_id == vehicle_id
            )
        ]

        # Sort by start time, newest first
        sessions.sort(key=lambda s: s.start_time, reverse=True)

        return sessions[:limit]

    async def get_statistics(
        self,
        vehicle_id: Optional[str] = None,
        days: int = 30,
    ) -> dict:
        """Calculate charging statistics.

        Args:
            vehicle_id: Filter by vehicle (None for all)
            days: Number of days to analyze

        Returns:
            Dictionary with statistics
        """
        sessions = await self.get_session_history(vehicle_id, days, limit=10000)

        if not sessions:
            return {
                "period_days": days,
                "total_sessions": 0,
                "total_energy_kwh": 0,
                "solar_energy_kwh": 0,
                "grid_energy_kwh": 0,
                "solar_percentage": 0,
                "total_cost_dollars": 0,
                "total_savings_dollars": 0,
                "avg_cost_per_kwh_cents": 0,
                "avg_session_duration_minutes": 0,
                "avg_session_energy_kwh": 0,
                "by_vehicle": {},
                "by_charger": {},
                "by_day": [],
            }

        # Calculate totals
        total_energy = sum(s.total_energy_kwh for s in sessions)
        solar_energy = sum(s.solar_energy_kwh for s in sessions)
        grid_energy = sum(s.grid_energy_kwh for s in sessions)
        total_cost = sum(s.total_cost_cents for s in sessions)
        total_savings = sum(s.net_savings_cents for s in sessions)

        # Calculate per-vehicle stats.  Charger-metered sessions group by the
        # car they were attributed to, not the charger key.
        by_vehicle: Dict[str, dict] = {}
        by_charger: Dict[str, dict] = {}
        for session in sessions:
            for key, bucket in (
                (session.effective_vehicle_id, by_vehicle),
                (session.charger_id, by_charger),
            ):
                if not key:
                    continue
                if key not in bucket:
                    bucket[key] = {
                        "sessions": 0,
                        "energy_kwh": 0,
                        "solar_energy_kwh": 0,
                        "grid_energy_kwh": 0,
                        "cost_cents": 0,
                        "savings_dollars": 0,
                    }
                bucket[key]["sessions"] += 1
                bucket[key]["energy_kwh"] += session.total_energy_kwh
                bucket[key]["solar_energy_kwh"] += session.solar_energy_kwh
                bucket[key]["grid_energy_kwh"] += session.grid_energy_kwh
                bucket[key]["cost_cents"] += session.total_cost_cents
                bucket[key]["savings_dollars"] += session.net_savings_cents / 100

        names = self._vehicle_display_names()
        for bucket in (by_vehicle, by_charger):
            for key, stats in bucket.items():
                energy = stats["energy_kwh"]
                cost_cents = stats.pop("cost_cents")
                stats["solar_percentage"] = (
                    (stats["solar_energy_kwh"] / energy) * 100 if energy > 0 else 0
                )
                stats["cost_dollars"] = round(cost_cents / 100, 2)
                stats["avg_cost_per_kwh_cents"] = (
                    round(cost_cents / energy, 1) if energy > 0 else 0
                )
                stats["energy_kwh"] = round(energy, 2)
                stats["solar_energy_kwh"] = round(stats["solar_energy_kwh"], 2)
                stats["grid_energy_kwh"] = round(stats["grid_energy_kwh"], 2)
                stats["savings_dollars"] = round(stats["savings_dollars"], 2)
        for key, stats in by_vehicle.items():
            stats["display_name"] = (
                "Unassigned" if key == "unassigned" else names.get(key, key)
            )

        # Calculate daily totals
        by_day: Dict[str, dict] = {}
        for session in sessions:
            day = session.start_time[:10]  # YYYY-MM-DD
            if day not in by_day:
                by_day[day] = {
                    "date": day,
                    "energy_kwh": 0,
                    "solar_kwh": 0,
                    "cost_cents": 0,
                }
            by_day[day]["energy_kwh"] += session.total_energy_kwh
            by_day[day]["solar_kwh"] += session.solar_energy_kwh
            by_day[day]["cost_cents"] += session.total_cost_cents

        # Sort days chronologically
        daily_list = sorted(by_day.values(), key=lambda d: d["date"])

        # Calculate averages
        durations = [s.duration_minutes for s in sessions]
        energies = [s.total_energy_kwh for s in sessions]

        return {
            "period_days": days,
            "total_sessions": len(sessions),
            "total_energy_kwh": round(total_energy, 2),
            "solar_energy_kwh": round(solar_energy, 2),
            "grid_energy_kwh": round(grid_energy, 2),
            "solar_percentage": round((solar_energy / total_energy * 100) if total_energy > 0 else 0, 1),
            "total_cost_dollars": round(total_cost / 100, 2),
            "total_savings_dollars": round(total_savings / 100, 2),
            "avg_cost_per_kwh_cents": round((total_cost / total_energy) if total_energy > 0 else 0, 1),
            "avg_session_duration_minutes": round(statistics.mean(durations) if durations else 0, 1),
            "avg_session_energy_kwh": round(statistics.mean(energies) if energies else 0, 2),
            "by_vehicle": by_vehicle,
            "by_charger": by_charger,
            "by_day": daily_list,
            "environmental": {
                "co2_avoided_kg": round(solar_energy * 0.5, 1),  # ~0.5kg CO2 per kWh from grid
                "trees_equivalent": round(solar_energy * 0.5 / 21, 1),  # ~21kg CO2 per tree per year
            },
            "cost_comparison": {
                "equivalent_petrol_dollars": round(self._calculate_petrol_equivalent(total_energy), 2),
            },
        }

    async def get_energy_today(self) -> Dict[str, Any]:
        """Return EV charging energy since local midnight, including active sessions."""
        await self._load_sessions()
        now = dt_util.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        midnight_str = midnight.isoformat()
        # Loose string prefilter only; legacy timestamps may use another
        # offset, so energy_in_window applies the exact boundary.
        earliest_day = (midnight - timedelta(days=2)).date().isoformat()
        candidates = [
            s for s in self._sessions_cache
            if s.completed and (s.end_time or s.start_time) >= earliest_day
        ]
        candidates.extend(self.active_sessions.values())
        result = energy_in_window(candidates, midnight, now)
        result["since"] = midnight_str
        return result

    def _vehicle_display_names(self) -> Dict[str, str]:
        """Return configured vehicle names from the automation store."""
        names: Dict[str, str] = {}
        try:
            from .ev_session_attribution import vehicle_display_names

            for entry_data in (self.hass.data.get("power_sync") or {}).values():
                store = entry_data.get("automation_store") if isinstance(entry_data, dict) else None
                data = getattr(store, "_data", None)
                if isinstance(data, dict):
                    names.update(vehicle_display_names(data))
        except Exception as err:  # pragma: no cover - names are cosmetic
            _LOGGER.debug("Could not read vehicle names for charging stats: %s", err)
        return names

    async def reassign_session(
        self,
        session_id: str,
        vehicle_id: Optional[str],
    ) -> Optional[ChargingSession]:
        """Manually attribute a session to a vehicle (``None`` unassigns)."""
        async with self._session_lock:
            await self._load_sessions()
            target = next((s for s in self._sessions_cache if s.id == session_id), None)
            active = next((s for s in self.active_sessions.values() if s.id == session_id), None)
            session = target or active
            if session is None:
                return None
            if vehicle_id:
                session.set_attribution(vehicle_id, "manual")
            else:
                session.attributed_vehicle_id = None
                session.attribution_source = "unassigned" if session.charger_id else None
            if target is not None:
                await self._save_sessions()
            return session

    async def mark_metered_by(self, vehicle_id: str, metering_session_id: str) -> bool:
        """Mark an active PowerSync session as metered by a charger-poll session."""
        session = self.active_sessions.get(vehicle_id)
        if session is None or session.id == metering_session_id:
            return False
        session.metered_by_session_id = metering_session_id
        return True

    def _calculate_petrol_equivalent(self, energy_kwh: float) -> float:
        """Calculate equivalent petrol cost for same distance.

        Assumes:
        - 6 km/kWh for EV
        - 12 km/L for petrol car
        - $2.00/L petrol price
        """
        ev_km = energy_kwh * 6
        petrol_litres = ev_km / 12
        return petrol_litres * 2.0


def _overlap_fraction(
    span_start: Optional[str],
    span_end: Optional[str],
    window_start: datetime,
    window_end: datetime,
) -> float:
    """Return the share of ``[span_start, span_end]`` inside the window."""
    try:
        begin = _parse_aware(span_start) if span_start else None
        finish = _parse_aware(span_end) if span_end else window_end
    except (ValueError, TypeError):
        return 0.0
    if begin is None:
        return 0.0
    if finish <= begin:
        # A zero-length span counts wholly on whichever side it sits.
        return 1.0 if window_start <= begin <= window_end else 0.0
    inside = (min(finish, window_end) - max(begin, window_start)).total_seconds()
    if inside <= 0:
        return 0.0
    return min(1.0, inside / (finish - begin).total_seconds())


def energy_in_window(
    sessions: List[ChargingSession],
    window_start: datetime,
    window_end: datetime,
) -> Dict[str, Any]:
    """Sum EV charging energy delivered between two instants.

    Active readings count by their own timestamp; completed segments, and any
    energy not represented by a segment, are prorated over their span so a
    session crossing midnight only contributes what was charged today.
    """
    total = solar = grid = 0.0
    contributing = 0
    for session in sessions:
        if _is_metered_elsewhere(session):
            continue
        s_total = s_solar = s_grid = 0.0
        covered = 0.0
        for seg in session.segments:
            seg_energy = float(seg.energy_kwh or 0.0)
            covered += seg_energy
            share = _overlap_fraction(seg.start_time, seg.end_time, window_start, window_end)
            s_total += seg_energy * share
            s_solar += float(seg.solar_power_kwh or 0.0) * share
            s_grid += float(seg.grid_power_kwh or 0.0) * share
        for reading in session._current_segment_readings:
            energy = float(reading.get("energy_kwh") or 0.0)
            covered += energy
            try:
                at = _parse_aware(reading.get("timestamp") or "")
            except (ValueError, TypeError):
                continue
            if window_start < at <= window_end:
                s_total += energy
                s_solar += float(reading.get("solar_kwh") or 0.0)
                s_grid += float(reading.get("grid_kwh") or 0.0)
        residual = float(session.total_energy_kwh or 0.0) - covered
        if residual > 1e-6:
            share = _overlap_fraction(
                session.start_time,
                session.end_time or session.last_reading_time,
                window_start,
                window_end,
            )
            s_total += residual * share
        if s_total > 1e-6:
            contributing += 1
            total += s_total
            solar += s_solar
            grid += s_grid
    return {
        "energy_kwh": round(total, 3),
        "solar_energy_kwh": round(solar, 3),
        "grid_energy_kwh": round(grid, 3),
        "sessions": contributing,
    }


def _is_metered_elsewhere(session: ChargingSession) -> bool:
    """Hide an empty owner session whose energy another session metered."""
    return bool(session.metered_by_session_id) and session.total_energy_kwh <= 0


# Global session manager instance (initialized by __init__.py)
_session_manager: Optional[ChargingSessionManager] = None


def get_session_manager() -> Optional[ChargingSessionManager]:
    """Get the global session manager instance."""
    return _session_manager


def set_session_manager(manager: ChargingSessionManager) -> None:
    """Set the global session manager instance."""
    global _session_manager
    _session_manager = manager
