"""Provider-neutral learning for effective battery round-trip efficiency.

The optimiser models aggregate AC-side battery power.  With generic SOC and
power telemetry, usable capacity and separate directional efficiencies are not
jointly identifiable.  This module therefore learns only effective round-trip
efficiency from completed charge/discharge loops that return to the same SOC
band.  It is deliberately pure: Home Assistant persistence and optimiser
application are owned by the coordinator.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
import math
from statistics import median
from typing import Any


STORE_VERSION = 1
HISTORY_DAYS = 30
MAX_HISTORY_SAMPLES = 60
MAX_REJECTION_REASONS = 24

DEFAULT_ONE_WAY_EFFICIENCY = 0.92
DEFAULT_ROUND_TRIP_EFFICIENCY = DEFAULT_ONE_WAY_EFFICIENCY**2
MIN_ROUND_TRIP_EFFICIENCY = 0.75
MAX_ROUND_TRIP_EFFICIENCY = 0.98

MIN_VALID_CYCLES = 5
FULL_CONFIDENCE_CYCLES = 10
MIN_VALID_DAYS = 3
FULL_CONFIDENCE_DAYS = 7
MIN_EQUIVALENT_FULL_CYCLES = 1.5
FULL_CONFIDENCE_EQUIVALENT_CYCLES = 4.0

MIN_SOC_EXCURSION = 0.10
ANCHOR_SOC_MIN = 0.05
ANCHOR_SOC_MAX = 0.95
ANCHOR_POWER_KW = 0.15
MIN_DIRECTIONAL_ENERGY_KWH = 0.25
MIN_DIRECTIONAL_CAPACITY_FRACTION = 0.08
MIN_SAMPLE_GAP_SECONDS = 30
MAX_SAMPLE_GAP_SECONDS = 15 * 60
MAX_CYCLE_DURATION = timedelta(hours=72)
# A discarded loop spanning at least this much SOC re-anchors at its midpoint,
# which the same charge/discharge pattern crosses in both directions.
MIN_PENDING_ANCHOR_SPAN = 2 * MIN_SOC_EXCURSION

MAX_UPWARD_ONE_WAY_STEP = 0.002
MAX_DOWNWARD_ONE_WAY_STEP = 0.004
ONE_WAY_QUANTUM = 0.001

# Overnight loss: energy the battery uses while serving a small load, beyond
# what the applied conversion efficiency already explains.
IDLE_LOSS_MIN_NIGHTS = 5
IDLE_LOSS_FULL_CONFIDENCE_NIGHTS = 7
IDLE_LOSS_MAX_NIGHTS = 30
IDLE_LOSS_MIN_HOURS = 3.0
IDLE_LOSS_MAX_HOURS = 16.0
IDLE_LOSS_MIN_SOC_DROP = 0.05
IDLE_LOSS_START_SOC_MAX = 0.97
# Serving more than this share of capacity per hour is not a small load.
IDLE_LOSS_MAX_LOAD_C_RATE = 0.05
IDLE_LOSS_MIN_POWER_KW = 0.02
IDLE_LOSS_CHARGE_POWER_KW = 0.05
# A kettle or a brief grid hand-over does not end a night's measurement.
IDLE_LOSS_MAX_INTERRUPTION = timedelta(minutes=15)
IDLE_LOSS_MAX_SOC_RISE = 0.015
# Never plan for more than this, whatever was measured.
IDLE_LOSS_MAX_KW = 0.3
IDLE_LOSS_MAX_CAPACITY_SHARE = 0.02
# A larger reading means a wrong capacity or a recalibrated charge level.
IDLE_LOSS_IMPLAUSIBLE_FACTOR = 2.0
IDLE_LOSS_DEADBAND_KW = 0.02


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _integrate_nonnegative_linear(
    start: float,
    end: float,
    duration_hours: float,
) -> float:
    """Integrate the positive part of a linearly changing signal.

    Power telemetry can change sign between two observations.  Integrating
    ``max(start, 0)`` and ``max(end, 0)`` as one trapezoid counts both sides of
    that sign change as if the signal were positive for the full interval.
    Split the interval at the analytic zero crossing instead.
    """
    if duration_hours <= 0.0:
        return 0.0
    if start <= 0.0 and end <= 0.0:
        return 0.0
    if start >= 0.0 and end >= 0.0:
        return (start + end) * 0.5 * duration_hours
    if start < 0.0 < end:
        zero_fraction = -start / (end - start)
        return end * (1.0 - zero_fraction) * 0.5 * duration_hours
    if start > 0.0 > end:
        zero_fraction = start / (start - end)
        return start * zero_fraction * 0.5 * duration_hours
    # One endpoint is exactly zero.  The same-sign branches above already
    # handle it, but retain a finite fallback for unusual float inputs.
    return max(0.0, start, end) * 0.5 * duration_hours


def _integrate_directional_energy(
    start_power_kw: float,
    end_power_kw: float,
    duration_hours: float,
) -> tuple[float, float]:
    """Return charge and discharge energy for one linear power interval."""
    return (
        _integrate_nonnegative_linear(
            -start_power_kw,
            -end_power_kw,
            duration_hours,
        ),
        _integrate_nonnegative_linear(
            start_power_kw,
            end_power_kw,
            duration_hours,
        ),
    )


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def _weighted_quantile(
    values: list[tuple[float, float]],
    fraction: float,
) -> float | None:
    """Return a deterministic weighted empirical quantile."""
    valid = sorted(
        (value, weight)
        for value, weight in values
        if math.isfinite(value) and math.isfinite(weight) and weight > 0
    )
    if not valid:
        return None
    total = sum(weight for _, weight in valid)
    threshold = _clamp(fraction, 0.0, 1.0) * total
    cumulative = 0.0
    for value, weight in valid:
        cumulative += weight
        if cumulative + 1e-12 >= threshold:
            return value
    return valid[-1][0]


@dataclass(frozen=True)
class ResolvedOptimizerParameters:
    """Immutable physical and economic values used by one optimiser solve."""

    charge_efficiency: float = DEFAULT_ONE_WAY_EFFICIENCY
    discharge_efficiency: float = DEFAULT_ONE_WAY_EFFICIENCY
    physical_round_trip_efficiency: float = DEFAULT_ROUND_TRIP_EFFICIENCY
    economic_round_trip_efficiency: float = DEFAULT_ROUND_TRIP_EFFICIENCY
    battery_efficiency_confidence: float = 0.0
    battery_efficiency_source: str = "legacy"
    battery_efficiency_candidate_rte: float | None = None

    @classmethod
    def legacy(
        cls,
        one_way: float = DEFAULT_ONE_WAY_EFFICIENCY,
    ) -> "ResolvedOptimizerParameters":
        efficiency = _clamp(float(one_way), 0.01, 1.0)
        physical_rte = efficiency**2
        return cls(
            charge_efficiency=efficiency,
            discharge_efficiency=efficiency,
            physical_round_trip_efficiency=physical_rte,
            economic_round_trip_efficiency=min(
                physical_rte,
                DEFAULT_ROUND_TRIP_EFFICIENCY,
            ),
        )


@dataclass(frozen=True)
class BatteryEfficiencySample:
    """One accepted closed-cycle summary."""

    timestamp: str
    local_date: str
    round_trip_efficiency: float
    charge_kwh: float
    discharge_kwh: float
    capacity_kwh: float
    soc_span: float
    duration_hours: float
    energy_source: str = "integrated_ac_power"

    @property
    def equivalent_cycles(self) -> float:
        if self.capacity_kwh <= 0:
            return 0.0
        return min(self.charge_kwh, self.discharge_kwh) / self.capacity_kwh

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "local_date": self.local_date,
            "round_trip_efficiency": round(self.round_trip_efficiency, 6),
            "charge_kwh": round(self.charge_kwh, 6),
            "discharge_kwh": round(self.discharge_kwh, 6),
            "capacity_kwh": round(self.capacity_kwh, 6),
            "soc_span": round(self.soc_span, 6),
            "duration_hours": round(self.duration_hours, 6),
            "energy_source": self.energy_source,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BatteryEfficiencySample | None":
        if not isinstance(data, dict):
            return None
        timestamp = _parse_datetime(data.get("timestamp"))
        rte = _finite(data.get("round_trip_efficiency"))
        charge = _finite(data.get("charge_kwh"))
        discharge = _finite(data.get("discharge_kwh"))
        capacity = _finite(data.get("capacity_kwh"))
        soc_span = _finite(data.get("soc_span"))
        duration = _finite(data.get("duration_hours"))
        if (
            timestamp is None
            or rte is None
            or charge is None
            or discharge is None
            or capacity is None
            or soc_span is None
            or duration is None
            or not MIN_ROUND_TRIP_EFFICIENCY <= rte <= MAX_ROUND_TRIP_EFFICIENCY
            or min(charge, discharge, capacity, duration) <= 0
        ):
            return None
        return cls(
            timestamp=timestamp.isoformat(),
            local_date=str(data.get("local_date") or timestamp.date().isoformat()),
            round_trip_efficiency=rte,
            charge_kwh=charge,
            discharge_kwh=discharge,
            capacity_kwh=capacity,
            soc_span=max(0.0, soc_span),
            duration_hours=duration,
            energy_source=str(data.get("energy_source") or "integrated_ac_power"),
        )


@dataclass
class _ActiveCycle:
    """Measurements accumulated toward one closed SOC loop."""

    state: str
    anchor_timestamp: datetime
    anchor_soc: float
    last_timestamp: datetime
    last_soc: float
    last_power_kw: float
    capacity_kwh: float
    topology_fingerprint: str
    energy_source: str
    charge_kwh: float = 0.0
    discharge_kwh: float = 0.0
    min_soc: float = 1.0
    max_soc: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["anchor_timestamp"] = self.anchor_timestamp.isoformat()
        data["last_timestamp"] = self.last_timestamp.isoformat()
        return data

    @classmethod
    def from_dict(
        cls, data: Any, topology_fingerprint: str | None
    ) -> "_ActiveCycle | None":
        if (
            not isinstance(data, dict)
            or not topology_fingerprint
            or data.get("topology_fingerprint") != topology_fingerprint
            or data.get("energy_source") != "integrated_ac_power"
            or data.get("state") not in ("anchored", "excursion")
        ):
            return None
        try:
            anchor_timestamp = datetime.fromisoformat(data["anchor_timestamp"])
            last_timestamp = datetime.fromisoformat(data["last_timestamp"])
        except (KeyError, TypeError, ValueError):
            return None
        if (
            anchor_timestamp.tzinfo is None
            or last_timestamp.tzinfo is None
            or not timedelta(0) <= last_timestamp - anchor_timestamp <= MAX_CYCLE_DURATION
        ):
            return None

        anchor_soc = _finite(data.get("anchor_soc"))
        last_soc = _finite(data.get("last_soc"))
        last_power_kw = _finite(data.get("last_power_kw"))
        capacity_kwh = _finite(data.get("capacity_kwh"))
        charge_kwh = _finite(data.get("charge_kwh"))
        discharge_kwh = _finite(data.get("discharge_kwh"))
        min_soc = _finite(data.get("min_soc"))
        max_soc = _finite(data.get("max_soc"))
        if (
            anchor_soc is None
            or last_soc is None
            or last_power_kw is None
            or capacity_kwh is None
            or charge_kwh is None
            or discharge_kwh is None
            or min_soc is None
            or max_soc is None
            or not ANCHOR_SOC_MIN <= anchor_soc <= ANCHOR_SOC_MAX
            or not 0.0 <= min_soc <= min(anchor_soc, last_soc)
            or not max(anchor_soc, last_soc) <= max_soc <= 1.0
            or capacity_kwh <= 0
            or min(charge_kwh, discharge_kwh) < 0
        ):
            return None
        return cls(
            state=data["state"],
            anchor_timestamp=anchor_timestamp,
            anchor_soc=anchor_soc,
            last_timestamp=last_timestamp,
            last_soc=last_soc,
            last_power_kw=last_power_kw,
            capacity_kwh=capacity_kwh,
            topology_fingerprint=topology_fingerprint,
            energy_source=data["energy_source"],
            charge_kwh=charge_kwh,
            discharge_kwh=discharge_kwh,
            min_soc=min_soc,
            max_soc=max_soc,
        )


@dataclass(frozen=True)
class IdleLossSample:
    """One night's low-power discharge, kept as raw measurements.

    The loss is derived when it is used, against the discharge efficiency the
    plan applies at that time, so energy that efficiency already accounts for
    is never counted twice.
    """

    timestamp: str
    night: str
    soc_drop: float
    discharge_kwh: float
    duration_hours: float
    capacity_kwh: float

    def loss_kw(self, discharge_efficiency: float) -> float:
        """Return AC-equivalent power lost beyond the conversion efficiency."""
        available_kwh = self.capacity_kwh * self.soc_drop * discharge_efficiency
        return (available_kwh - self.discharge_kwh) / self.duration_hours

    @classmethod
    def from_dict(cls, data: Any) -> "IdleLossSample | None":
        if not isinstance(data, dict):
            return None
        timestamp = _parse_datetime(data.get("timestamp"))
        night = data.get("night")
        numbers = [
            _finite(data.get(key))
            for key in ("soc_drop", "discharge_kwh", "duration_hours", "capacity_kwh")
        ]
        if (
            timestamp is None
            or not isinstance(night, str)
            or not night
            or any(value is None or value <= 0 for value in numbers)
            or numbers[0] > 1.0
        ):
            return None
        return cls(timestamp.isoformat(), night, *numbers)


@dataclass
class _IdleLossSegment:
    """An open low-power discharge.

    ``end`` values describe the last low-power reading. Energy measured during
    an interruption is held in ``pending_kwh`` until the low load resumes.
    """

    start: datetime
    start_soc: float
    capacity_kwh: float
    last: datetime
    last_power_kw: float
    end: datetime
    end_soc: float
    discharge_kwh: float = 0.0
    pending_kwh: float = 0.0


@dataclass
class IdleLossLearner:
    """Learn the battery loss that a round-trip efficiency cannot describe.

    A battery serving a small load for hours loses roughly constant power to
    its own electronics. One proportional efficiency understates that loss, so
    a plan based on it runs out of energy before sunrise.
    """

    nights: list[IdleLossSample] = field(default_factory=list)
    _segment: _IdleLossSegment | None = field(default=None, init=False, repr=False)

    def reset(self) -> None:
        self.nights.clear()
        self._segment = None

    def observe(
        self,
        *,
        timestamp: datetime,
        soc: float,
        power_kw: float,
        capacity_kwh: float,
    ) -> bool:
        """Observe one valid reading; return whether a night was recorded."""
        low_load = (
            IDLE_LOSS_MIN_POWER_KW
            <= power_kw
            <= capacity_kwh * IDLE_LOSS_MAX_LOAD_C_RATE
        )
        segment = self._segment
        recorded = False
        if segment is not None:
            gap = (timestamp - segment.last).total_seconds()
            if 0 <= gap < MIN_SAMPLE_GAP_SECONDS:
                return False
            if (
                not 0 <= gap <= MAX_SAMPLE_GAP_SECONDS
                or power_kw < -IDLE_LOSS_CHARGE_POWER_KW
                or soc > segment.end_soc + IDLE_LOSS_MAX_SOC_RISE
                or timestamp - segment.end > IDLE_LOSS_MAX_INTERRUPTION
                or timestamp - segment.start > timedelta(hours=IDLE_LOSS_MAX_HOURS)
            ):
                recorded = self._close()
                segment = None
            else:
                _, discharged = _integrate_directional_energy(
                    segment.last_power_kw, power_kw, gap / 3600.0
                )
                segment.pending_kwh += discharged
                segment.last = timestamp
                segment.last_power_kw = power_kw
                if low_load:
                    segment.discharge_kwh += segment.pending_kwh
                    segment.pending_kwh = 0.0
                    segment.end = timestamp
                    segment.end_soc = soc
        if segment is None and low_load and soc <= IDLE_LOSS_START_SOC_MAX:
            self._segment = _IdleLossSegment(
                start=timestamp,
                start_soc=soc,
                capacity_kwh=capacity_kwh,
                last=timestamp,
                last_power_kw=power_kw,
                end=timestamp,
                end_soc=soc,
            )
        return recorded

    def _close(self) -> bool:
        """End the open discharge and keep it if it measured enough."""
        segment, self._segment = self._segment, None
        if segment is None:
            return False
        hours = (segment.end - segment.start).total_seconds() / 3600.0
        drop = segment.start_soc - segment.end_soc
        if (
            hours < IDLE_LOSS_MIN_HOURS
            or drop + 1e-9 < IDLE_LOSS_MIN_SOC_DROP
            or segment.discharge_kwh <= 0
        ):
            return False
        sample = IdleLossSample(
            timestamp=segment.end.isoformat(),
            # Evening and early morning belong to the same night.
            night=(segment.end - timedelta(hours=12)).date().isoformat(),
            soc_drop=drop,
            discharge_kwh=segment.discharge_kwh,
            duration_hours=hours,
            capacity_kwh=segment.capacity_kwh,
        )
        if (
            abs(sample.loss_kw(DEFAULT_ONE_WAY_EFFICIENCY))
            > self._limit_kw(sample.capacity_kwh) * IDLE_LOSS_IMPLAUSIBLE_FACTOR
        ):
            return False
        same_night = next(
            (item for item in self.nights if item.night == sample.night), None
        )
        if same_night is not None:
            # One night is one piece of evidence: keep its longest reading.
            if same_night.duration_hours >= sample.duration_hours:
                return False
            self.nights.remove(same_night)
        self.nights = [*self.nights, sample][-IDLE_LOSS_MAX_NIGHTS:]
        return True

    @staticmethod
    def _limit_kw(capacity_kwh: float) -> float:
        return min(IDLE_LOSS_MAX_KW, capacity_kwh * IDLE_LOSS_MAX_CAPACITY_SHARE)

    def _recent(self, now: datetime) -> list[IdleLossSample]:
        cutoff = now - timedelta(days=HISTORY_DAYS)
        return [
            sample
            for sample in self.nights
            if (at := _parse_datetime(sample.timestamp)) is not None and at >= cutoff
        ]

    def measured_kw(self, discharge_efficiency: float, now: datetime) -> float | None:
        """Return the median nightly loss, or None before any night."""
        losses = [s.loss_kw(discharge_efficiency) for s in self._recent(now)]
        return median(losses) if losses else None

    def applied_kw(self, discharge_efficiency: float, now: datetime) -> float:
        """Return the loss to plan for; zero until enough nights agree."""
        recent = self._recent(now)
        if len(recent) < IDLE_LOSS_MIN_NIGHTS:
            return 0.0
        measured = self.measured_kw(discharge_efficiency, now) or 0.0
        confidence = min(1.0, len(recent) / IDLE_LOSS_FULL_CONFIDENCE_NIGHTS)
        loss = min(measured * confidence, self._limit_kw(recent[-1].capacity_kwh))
        return round(loss, 3) if loss >= IDLE_LOSS_DEADBAND_KW else 0.0

    def diagnostics(self, applied_kw: float, efficiency: float, now: datetime) -> dict[str, Any]:
        measured = self.measured_kw(efficiency, now)
        return {
            "applied_kw": round(applied_kw, 3),
            "measured_kw": round(measured, 3) if measured is not None else None,
            "nights": len(self._recent(now)),
            "nights_needed": IDLE_LOSS_MIN_NIGHTS,
        }

    def to_dict(self) -> dict[str, Any]:
        return {"nights": [asdict(sample) for sample in self.nights]}

    @classmethod
    def from_dict(cls, data: Any) -> "IdleLossLearner":
        raw = data.get("nights") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return cls()
        return cls(nights=[
            sample
            for item in raw[-IDLE_LOSS_MAX_NIGHTS:]
            if (sample := IdleLossSample.from_dict(item)) is not None
        ])


def idle_loss_series(
    load_kw: list[float],
    solar_kw: list[float],
    loss_kw: float,
    max_grid_import_kw: float | None = None,
) -> list[float]:
    """Return the battery loss to plan for in each slot.

    It applies while the home needs more than solar provides, which is when a
    battery serves it. It never lifts demand past a configured import limit.
    """
    series: list[float] = []
    for index, load in enumerate(load_kw):
        net_kw = float(load or 0.0) - (
            float(solar_kw[index] or 0.0) if index < len(solar_kw) else 0.0
        )
        loss = max(0.0, loss_kw) if net_kw > 0.0 else 0.0
        if max_grid_import_kw is not None:
            loss = min(loss, max(0.0, max_grid_import_kw - net_kw))
        series.append(loss)
    return series


def remove_idle_loss_from_result(result: Any, loss_kw: list[float] | None) -> Any:
    """Report real home use after a solve that planned for battery loss.

    The solver sees the loss as demand. Published powers and commands must
    describe the home alone, while charge levels keep the loss.
    """
    if not loss_kw or not any(loss_kw):
        return result
    schedule = result.schedule
    actions = list(schedule.actions or [])
    consumed_w = schedule.battery_consume_w
    grid_import_w = list(result.grid_import_w or [])
    for index, action in enumerate(actions):
        loss_w = loss_kw[index] * 1000.0 if index < len(loss_kw) else 0.0
        if loss_w <= 0.0:
            continue
        if action.grid_import_target_w is not None:
            # This target is a command: the site meter must see home use only.
            action = actions[index] = replace(
                action,
                grid_import_target_w=round(
                    max(0.0, action.grid_import_target_w - loss_w), 1
                ),
            )
        from_battery_w = min(loss_w, max(0.0, consumed_w[index]))
        if from_battery_w > 0.0:
            discharge_w = round(action.battery_discharge_w - from_battery_w, 1)
            changes = {"battery_discharge_w": discharge_w}
            if action.action not in ("export", "discharge"):
                changes["power_w"] = round(
                    max(0.0, action.power_w - from_battery_w), 1
                )
            actions[index] = replace(action, **changes)
        if index < len(grid_import_w):
            grid_import_w[index] = max(
                0.0, grid_import_w[index] - (loss_w - from_battery_w)
            )
    return replace(
        result,
        schedule=replace(schedule, actions=actions),
        grid_import_w=grid_import_w,
    )


@dataclass(frozen=True)
class ObservationResult:
    changed: bool
    accepted_cycle: bool = False
    rejection_reason: str | None = None


@dataclass
class BatteryEfficiencyLearner:
    """Learn effective AC round-trip efficiency from closed battery cycles."""

    history: list[BatteryEfficiencySample] = field(default_factory=list)
    rejections: Counter[str] = field(default_factory=Counter)
    applied_one_way_efficiency: float = DEFAULT_ONE_WAY_EFFICIENCY
    topology_fingerprint: str | None = None
    last_accepted_cycle: str | None = None
    last_rejection_reason: str | None = None
    idle_loss: IdleLossLearner = field(default_factory=IdleLossLearner)
    _active: _ActiveCycle | None = field(default=None, init=False, repr=False)
    _pending_anchor_soc: float | None = field(default=None, init=False, repr=False)
    _pending_last_soc: float | None = field(default=None, init=False, repr=False)
    _pending_since: datetime | None = field(default=None, init=False, repr=False)

    @property
    def state(self) -> str:
        return self._active.state if self._active is not None else "idle"

    def _reject(self, reason: str) -> ObservationResult:
        reason = reason or "invalid_observation"
        self.rejections[reason] += 1
        self.last_rejection_reason = reason
        active = self._active
        if (
            active is not None
            and active.max_soc - active.min_soc + 1e-9 >= MIN_PENDING_ANCHOR_SPAN
        ):
            # Re-anchoring at whatever SOC follows a rejection often lands on
            # a daily extreme (an overnight reserve floor), which later days
            # need not recross; the 72 h timeout then re-anchors at the same
            # time of day and repeats.  Wait for the discarded loop's
            # midpoint instead.
            self._pending_anchor_soc = _clamp(
                (active.max_soc + active.min_soc) * 0.5,
                ANCHOR_SOC_MIN,
                ANCHOR_SOC_MAX,
            )
            self._pending_last_soc = active.last_soc
            self._pending_since = active.last_timestamp
        self._active = None
        if len(self.rejections) > MAX_REJECTION_REASONS:
            for key, _ in self.rejections.most_common()[MAX_REJECTION_REASONS:]:
                del self.rejections[key]
        return ObservationResult(True, False, reason)

    def ensure_topology(self, topology_fingerprint: str) -> bool:
        """Reset persisted evidence when the aggregate battery boundary changes."""
        if not topology_fingerprint:
            return False
        if self.topology_fingerprint is None:
            self.topology_fingerprint = topology_fingerprint
            return True
        if self.topology_fingerprint == topology_fingerprint:
            return False
        self.history.clear()
        self.idle_loss.reset()
        self.applied_one_way_efficiency = DEFAULT_ONE_WAY_EFFICIENCY
        self.topology_fingerprint = topology_fingerprint
        self._active = None
        self._clear_pending_anchor()
        self.rejections["topology_changed"] += 1
        self.last_rejection_reason = "topology_changed"
        return True

    def _clear_pending_anchor(self) -> None:
        self._pending_anchor_soc = None
        self._pending_last_soc = None
        self._pending_since = None

    def _start_anchor(
        self,
        *,
        timestamp: datetime,
        soc: float,
        power_kw: float,
        capacity_kwh: float,
        topology_fingerprint: str,
        energy_source: str,
    ) -> bool:
        if not ANCHOR_SOC_MIN <= soc <= ANCHOR_SOC_MAX:
            return False
        self._clear_pending_anchor()
        self._active = _ActiveCycle(
            state="anchored",
            anchor_timestamp=timestamp,
            anchor_soc=soc,
            last_timestamp=timestamp,
            last_soc=soc,
            last_power_kw=power_kw,
            capacity_kwh=capacity_kwh,
            topology_fingerprint=topology_fingerprint,
            energy_source=energy_source,
            min_soc=soc,
            max_soc=soc,
        )
        return True

    @staticmethod
    def _return_crossing_fraction(
        active: _ActiveCycle,
        soc: float,
    ) -> float | None:
        """Return the interval fraction at which the anchor SOC is crossed.

        A return is directional: after an upward excursion, the previous
        sample must be above the anchor and the current sample must be at or
        below it.  The downward case is the mirror image.  Merely being near
        the anchor therefore cannot close a cycle.
        """
        anchor = active.anchor_soc
        if active.max_soc - anchor + 1e-9 >= MIN_SOC_EXCURSION:
            if active.last_soc > anchor and soc <= anchor:
                denominator = active.last_soc - soc
                if denominator > 0.0:
                    return _clamp(
                        (active.last_soc - anchor) / denominator,
                        0.0,
                        1.0,
                    )
        if anchor - active.min_soc + 1e-9 >= MIN_SOC_EXCURSION:
            if active.last_soc < anchor and soc >= anchor:
                denominator = soc - active.last_soc
                if denominator > 0.0:
                    return _clamp(
                        (anchor - active.last_soc) / denominator,
                        0.0,
                        1.0,
                    )
        return None

    def _accept_and_reanchor(
        self,
        active: _ActiveCycle,
        *,
        crossing_timestamp: datetime,
        current_timestamp: datetime,
        current_soc: float,
        current_power_kw: float,
    ) -> ObservationResult:
        """Accept one loop and seed the next loop from the current sample.

        ``crossing_timestamp`` is the exact end of the accepted loop.  When
        the current sample overshoots that crossing, the remainder is
        deliberately discarded and the next loop starts at the current
        observation; this avoids reusing energy in two accepted loops.
        """
        result = self._accept_cycle(active, crossing_timestamp)
        if result.accepted_cycle and ANCHOR_SOC_MIN <= current_soc <= ANCHOR_SOC_MAX:
            self._start_anchor(
                timestamp=current_timestamp,
                soc=current_soc,
                power_kw=current_power_kw,
                capacity_kwh=active.capacity_kwh,
                topology_fingerprint=active.topology_fingerprint,
                energy_source=active.energy_source,
            )
        return result

    def _reject_and_reanchor(
        self,
        reason: str,
        *,
        timestamp: datetime,
        soc: float,
        power_kw: float,
        capacity_kwh: float,
        topology_fingerprint: str,
        energy_source: str,
    ) -> ObservationResult:
        """Discard a stale loop while seeding a new loop from this sample."""
        result = self._reject(reason)
        if self._pending_anchor_soc is not None:
            self._pending_last_soc = soc
            return result
        self._start_anchor(
            timestamp=timestamp,
            soc=soc,
            power_kw=power_kw,
            capacity_kwh=capacity_kwh,
            topology_fingerprint=topology_fingerprint,
            energy_source=energy_source,
        )
        return result

    def _accept_cycle(
        self,
        active: _ActiveCycle,
        timestamp: datetime,
    ) -> ObservationResult:
        rte = active.discharge_kwh / active.charge_kwh
        if not MIN_ROUND_TRIP_EFFICIENCY <= rte <= MAX_ROUND_TRIP_EFFICIENCY:
            return self._reject("implausible_efficiency")
        duration_hours = (timestamp - active.anchor_timestamp).total_seconds() / 3600.0
        sample = BatteryEfficiencySample(
            timestamp=timestamp.isoformat(),
            local_date=timestamp.date().isoformat(),
            round_trip_efficiency=rte,
            charge_kwh=active.charge_kwh,
            discharge_kwh=active.discharge_kwh,
            capacity_kwh=active.capacity_kwh,
            soc_span=active.max_soc - active.min_soc,
            duration_hours=duration_hours,
            energy_source=active.energy_source,
        )
        self.history.append(sample)
        self.history = self.history[-MAX_HISTORY_SAMPLES:]
        self.last_accepted_cycle = sample.timestamp
        self.last_rejection_reason = None
        self._active = None
        self._update_applied_efficiency(timestamp)
        return ObservationResult(True, True, None)

    def observe(
        self,
        *,
        timestamp: datetime,
        soc: Any,
        battery_power_kw: Any,
        capacity_kwh: Any,
        topology_fingerprint: str,
        energy_source: str = "integrated_ac_power",
        valid: bool = True,
        skip_reason: str | None = None,
    ) -> ObservationResult:
        """Observe one normalized aggregate AC battery telemetry sample."""
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        soc_value = _finite(soc)
        power_kw = _finite(battery_power_kw)
        capacity = _finite(capacity_kwh)
        if not valid:
            return self._reject(skip_reason or "invalid_observation")
        if (
            soc_value is None
            or power_kw is None
            or capacity is None
            or capacity <= 0
        ):
            return self._reject(skip_reason or "invalid_telemetry")
        soc_value = soc_value / 100.0 if soc_value > 1.0 else soc_value
        if not 0.0 <= soc_value <= 1.0:
            return self._reject("invalid_soc")
        if not topology_fingerprint or energy_source != "integrated_ac_power":
            return self._reject("unknown_measurement_boundary")

        previous_topology = self.topology_fingerprint
        topology_changed = self.ensure_topology(topology_fingerprint)
        if topology_changed and previous_topology is not None:
            return ObservationResult(True, False, "topology_changed")

        night_recorded = self.idle_loss.observe(
            timestamp=timestamp,
            soc=soc_value,
            power_kw=power_kw,
            capacity_kwh=capacity,
        )
        result = self._observe_cycle(
            timestamp=timestamp,
            soc_value=soc_value,
            power_kw=power_kw,
            capacity=capacity,
            topology_fingerprint=topology_fingerprint,
            energy_source=energy_source,
        )
        # A completed night must be saved even when no cycle is open.
        return replace(result, changed=True) if night_recorded else result

    def _observe_cycle(
        self,
        *,
        timestamp: datetime,
        soc_value: float,
        power_kw: float,
        capacity: float,
        topology_fingerprint: str,
        energy_source: str,
    ) -> ObservationResult:
        """Advance the closed-cycle measurement with one valid reading."""
        self._prune(timestamp)
        active = self._active
        if (
            active is None
            and self._pending_anchor_soc is not None
            and self._pending_since is not None
            and timestamp - self._pending_since > MAX_CYCLE_DURATION
        ):
            # The cycling pattern no longer reaches the old midpoint.
            self._clear_pending_anchor()
        if active is None and self._pending_anchor_soc is not None:
            target = self._pending_anchor_soc
            previous = self._pending_last_soc
            self._pending_last_soc = soc_value
            if previous is None or (previous - target) * (soc_value - target) > 0:
                return ObservationResult(False)
        if active is None:
            if not self._start_anchor(
                timestamp=timestamp,
                soc=soc_value,
                power_kw=power_kw,
                capacity_kwh=capacity,
                topology_fingerprint=topology_fingerprint,
                energy_source=energy_source,
            ):
                # Clipped SOC samples are useful once a cycle is active, but
                # cannot establish an anchor for a new cycle.
                return self._reject("soc_boundary")
            return ObservationResult(True)

        if timestamp == active.last_timestamp:
            return ObservationResult(False)
        if timestamp < active.last_timestamp:
            return self._reject("backwards_timestamp")
        gap_seconds = (timestamp - active.last_timestamp).total_seconds()
        if gap_seconds < MIN_SAMPLE_GAP_SECONDS:
            return ObservationResult(False)
        if gap_seconds > MAX_SAMPLE_GAP_SECONDS:
            return self._reject_and_reanchor(
                "telemetry_gap",
                timestamp=timestamp,
                soc=soc_value,
                power_kw=power_kw,
                capacity_kwh=capacity,
                topology_fingerprint=topology_fingerprint,
                energy_source=energy_source,
            )
        if timestamp - active.anchor_timestamp > MAX_CYCLE_DURATION:
            return self._reject_and_reanchor(
                "cycle_timeout",
                timestamp=timestamp,
                soc=soc_value,
                power_kw=power_kw,
                capacity_kwh=capacity,
                topology_fingerprint=topology_fingerprint,
                energy_source=energy_source,
            )
        if (
            active.topology_fingerprint != topology_fingerprint
            or active.energy_source != energy_source
        ):
            return self._reject("measurement_source_changed")

        average_power_kw = (active.last_power_kw + power_kw) * 0.5
        soc_delta = soc_value - active.last_soc
        if active.state == "anchored":
            prior_excursion = max(
                abs(active.max_soc - active.anchor_soc),
                abs(active.min_soc - active.anchor_soc),
            )
            if prior_excursion + 1e-9 >= MIN_SOC_EXCURSION:
                active.state = "excursion"
        crossing_fraction = (
            self._return_crossing_fraction(active, soc_value)
            if active.state == "excursion"
            else None
        )
        # Validate the same interval prefix whose energy will be recorded.
        # At a sign change, the final power alone cannot describe the SOC
        # movement accumulated since the previous acquisition.
        direction_power_kw = average_power_kw
        if crossing_fraction is not None:
            crossing_power = active.last_power_kw + (
                power_kw - active.last_power_kw
            ) * crossing_fraction
            direction_power_kw = (active.last_power_kw + crossing_power) * 0.5
        if (
            abs(soc_delta) >= 0.002
            and abs(direction_power_kw) > ANCHOR_POWER_KW
            and direction_power_kw * soc_delta > 0
        ):
            return self._reject("power_soc_direction_mismatch")

        dt_hours = gap_seconds / 3600.0
        if crossing_fraction is not None:
            crossing_timestamp = active.last_timestamp + timedelta(
                seconds=gap_seconds * crossing_fraction
            )
            crossing_power_kw = active.last_power_kw + (
                power_kw - active.last_power_kw
            ) * crossing_fraction
            charge_kwh, discharge_kwh = _integrate_directional_energy(
                active.last_power_kw,
                crossing_power_kw,
                dt_hours * crossing_fraction,
            )
            min_energy = max(
                MIN_DIRECTIONAL_ENERGY_KWH,
                active.capacity_kwh * MIN_DIRECTIONAL_CAPACITY_FRACTION,
            )
            if (
                active.charge_kwh + charge_kwh >= min_energy
                and active.discharge_kwh + discharge_kwh >= min_energy
            ):
                active.charge_kwh += charge_kwh
                active.discharge_kwh += discharge_kwh
                # Do not integrate or retain the post-crossing remainder in
                # this cycle.  _accept_and_reanchor starts a fresh cycle from
                # the current observation, so accepted loops cannot overlap.
                return self._accept_and_reanchor(
                    active,
                    crossing_timestamp=crossing_timestamp,
                    current_timestamp=timestamp,
                    current_soc=soc_value,
                    current_power_kw=power_kw,
                )

        charge_kwh, discharge_kwh = _integrate_directional_energy(
            active.last_power_kw,
            power_kw,
            dt_hours,
        )
        active.charge_kwh += charge_kwh
        active.discharge_kwh += discharge_kwh
        active.last_timestamp = timestamp
        active.last_soc = soc_value
        active.last_power_kw = power_kw
        active.min_soc = min(active.min_soc, soc_value)
        active.max_soc = max(active.max_soc, soc_value)

        excursion = max(
            abs(active.max_soc - active.anchor_soc),
            abs(active.min_soc - active.anchor_soc),
        )
        if (
            active.state == "anchored"
            and excursion + 1e-9 >= MIN_SOC_EXCURSION
        ):
            active.state = "excursion"

        return ObservationResult(True)

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(days=HISTORY_DAYS)
        self.history = [
            sample
            for sample in self.history
            if (
                _parse_datetime(sample.timestamp)
                or datetime.min.replace(tzinfo=timezone.utc)
            )
            >= cutoff
        ][-MAX_HISTORY_SAMPLES:]

    def candidate_round_trip_efficiency(
        self,
        now: datetime | None = None,
    ) -> float | None:
        if now is not None:
            self._prune(now)
        weighted = [
            (sample.round_trip_efficiency, max(sample.equivalent_cycles, 1e-6))
            for sample in self.history
        ]
        candidate = _weighted_quantile(weighted, 0.25)
        if candidate is None:
            return None
        return _clamp(
            candidate,
            MIN_ROUND_TRIP_EFFICIENCY,
            MAX_ROUND_TRIP_EFFICIENCY,
        )

    def evidence(self, now: datetime | None = None) -> tuple[int, int, float]:
        if now is not None:
            self._prune(now)
        return (
            len(self.history),
            len({sample.local_date for sample in self.history}),
            sum(sample.equivalent_cycles for sample in self.history),
        )

    def confidence(self, now: datetime | None = None) -> float:
        cycles, days, equivalent_cycles = self.evidence(now)
        if (
            cycles < MIN_VALID_CYCLES
            or days < MIN_VALID_DAYS
            or equivalent_cycles < MIN_EQUIVALENT_FULL_CYCLES
        ):
            return 0.0
        return min(
            1.0,
            cycles / FULL_CONFIDENCE_CYCLES,
            days / FULL_CONFIDENCE_DAYS,
            equivalent_cycles / FULL_CONFIDENCE_EQUIVALENT_CYCLES,
        )

    def _update_applied_efficiency(self, now: datetime) -> None:
        confidence = self.confidence(now)
        candidate = self.candidate_round_trip_efficiency(now)
        if confidence <= 0 or candidate is None:
            self.applied_one_way_efficiency = DEFAULT_ONE_WAY_EFFICIENCY
            return
        target_rte = (
            DEFAULT_ROUND_TRIP_EFFICIENCY * (1.0 - confidence)
            + candidate * confidence
        )
        target = math.sqrt(_clamp(
            target_rte,
            MIN_ROUND_TRIP_EFFICIENCY,
            MAX_ROUND_TRIP_EFFICIENCY,
        ))
        current = _clamp(
            self.applied_one_way_efficiency,
            math.sqrt(MIN_ROUND_TRIP_EFFICIENCY),
            math.sqrt(MAX_ROUND_TRIP_EFFICIENCY),
        )
        if target > current:
            applied = min(target, current + MAX_UPWARD_ONE_WAY_STEP)
        else:
            applied = max(target, current - MAX_DOWNWARD_ONE_WAY_STEP)
        self.applied_one_way_efficiency = round(
            applied / ONE_WAY_QUANTUM
        ) * ONE_WAY_QUANTUM

    def resolved_parameters(
        self,
        *,
        application_enabled: bool = True,
        now: datetime | None = None,
    ) -> ResolvedOptimizerParameters:
        now = now or datetime.now(timezone.utc)
        candidate = self.candidate_round_trip_efficiency(now)
        confidence = self.confidence(now)
        if not application_enabled:
            return ResolvedOptimizerParameters(
                battery_efficiency_confidence=confidence,
                battery_efficiency_source="disabled",
                battery_efficiency_candidate_rte=candidate,
            )
        if confidence <= 0 or candidate is None:
            return ResolvedOptimizerParameters(
                battery_efficiency_confidence=0.0,
                battery_efficiency_source=(
                    "learning" if self.history else "cold_start"
                ),
                battery_efficiency_candidate_rte=candidate,
            )
        one_way = _clamp(
            self.applied_one_way_efficiency,
            math.sqrt(MIN_ROUND_TRIP_EFFICIENCY),
            math.sqrt(MAX_ROUND_TRIP_EFFICIENCY),
        )
        physical_rte = one_way**2
        return ResolvedOptimizerParameters(
            charge_efficiency=one_way,
            discharge_efficiency=one_way,
            physical_round_trip_efficiency=physical_rte,
            economic_round_trip_efficiency=min(
                physical_rte,
                DEFAULT_ROUND_TRIP_EFFICIENCY,
            ),
            battery_efficiency_confidence=confidence,
            battery_efficiency_source="learned",
            battery_efficiency_candidate_rte=candidate,
        )

    def planned_idle_loss_kw(
        self,
        parameters: ResolvedOptimizerParameters,
        *,
        application_enabled: bool = True,
        now: datetime | None = None,
    ) -> float:
        """Return the AC-equivalent loss to plan for beside ``parameters``."""
        if not application_enabled:
            return 0.0
        return self.idle_loss.applied_kw(
            parameters.discharge_efficiency, now or datetime.now(timezone.utc)
        )

    def diagnostics(
        self,
        *,
        application_enabled: bool = True,
        now: datetime | None = None,
        planning_parameters: ResolvedOptimizerParameters | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        resolved = self.resolved_parameters(
            application_enabled=application_enabled,
            now=now,
        )
        cycles, days, equivalent_cycles = self.evidence(now)
        # A loop completed during a solve becomes eligible on the next solve.
        # Show the frozen conversion values used by the published plan while
        # retaining the newest measured estimate and evidence below.
        applied = planning_parameters or resolved
        return {
            "state": resolved.battery_efficiency_source,
            "cycle_state": self.state,
            "application_enabled": application_enabled,
            "default_one_way_efficiency": DEFAULT_ONE_WAY_EFFICIENCY,
            "applied_one_way_efficiency": round(applied.charge_efficiency, 3),
            "physical_round_trip_efficiency": round(
                applied.physical_round_trip_efficiency,
                4,
            ),
            "economic_round_trip_efficiency": round(
                applied.economic_round_trip_efficiency,
                4,
            ),
            "candidate_round_trip_efficiency": (
                round(resolved.battery_efficiency_candidate_rte, 4)
                if resolved.battery_efficiency_candidate_rte is not None
                else None
            ),
            "confidence": round(resolved.battery_efficiency_confidence, 3),
            "valid_cycles": cycles,
            "distinct_days": days,
            "equivalent_full_cycles": round(equivalent_cycles, 3),
            "last_accepted_cycle": self.last_accepted_cycle,
            "last_rejection_reason": self.last_rejection_reason,
            "anchor_soc": (
                round(self._active.anchor_soc, 4)
                if self._active is not None
                else None
            ),
            "pending_anchor_soc": (
                round(self._pending_anchor_soc, 4)
                if self._pending_anchor_soc is not None
                else None
            ),
            "rejections": dict(self.rejections.most_common(MAX_REJECTION_REASONS)),
            "overnight_loss": self.idle_loss.diagnostics(
                self.planned_idle_loss_kw(
                    applied, application_enabled=application_enabled, now=now
                ),
                applied.discharge_efficiency,
                now,
            ),
            "energy_source": "integrated_ac_power",
            "measurement_boundary": "ac_system",
            "topology_fingerprint": self.topology_fingerprint,
            "store_version": STORE_VERSION,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "history": [
                sample.to_dict()
                for sample in self.history[-MAX_HISTORY_SAMPLES:]
            ],
            "rejections": dict(self.rejections.most_common(MAX_REJECTION_REASONS)),
            "applied_one_way_efficiency": round(self.applied_one_way_efficiency, 6),
            "topology_fingerprint": self.topology_fingerprint,
            "last_accepted_cycle": self.last_accepted_cycle,
            "last_rejection_reason": self.last_rejection_reason,
            "active_cycle": self._active.to_dict() if self._active is not None else None,
            "idle_loss": self.idle_loss.to_dict(),
            "pending_anchor_soc": self._pending_anchor_soc,
            "pending_anchor_since": (
                self._pending_since.isoformat()
                if self._pending_since is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BatteryEfficiencyLearner":
        if not isinstance(data, dict) or data.get("version") != STORE_VERSION:
            return cls()
        raw_history = data.get("history")
        if not isinstance(raw_history, list):
            raw_history = []
        history = [
            sample
            for raw in raw_history[-MAX_HISTORY_SAMPLES:]
            if (sample := BatteryEfficiencySample.from_dict(raw)) is not None
        ]
        applied = _finite(data.get("applied_one_way_efficiency"))
        if applied is None or not (
            math.sqrt(MIN_ROUND_TRIP_EFFICIENCY)
            <= applied
            <= math.sqrt(MAX_ROUND_TRIP_EFFICIENCY)
        ):
            applied = DEFAULT_ONE_WAY_EFFICIENCY
        raw_rejections = data.get("rejections")
        rejections = Counter()
        if isinstance(raw_rejections, dict):
            for reason, count in raw_rejections.items():
                try:
                    parsed = max(0, int(count))
                except (TypeError, ValueError):
                    continue
                if parsed:
                    rejections[str(reason)] = parsed
        learner = cls(
            history=history,
            rejections=Counter(
                dict(rejections.most_common(MAX_REJECTION_REASONS))
            ),
            applied_one_way_efficiency=applied,
            topology_fingerprint=(
                str(data.get("topology_fingerprint"))
                if data.get("topology_fingerprint")
                else None
            ),
            last_accepted_cycle=(
                str(data.get("last_accepted_cycle"))
                if data.get("last_accepted_cycle")
                else None
            ),
            last_rejection_reason=(
                str(data.get("last_rejection_reason"))
                if data.get("last_rejection_reason")
                else None
            ),
            idle_loss=IdleLossLearner.from_dict(data.get("idle_loss")),
        )
        learner._active = _ActiveCycle.from_dict(
            data.get("active_cycle"), learner.topology_fingerprint
        )
        pending = _finite(data.get("pending_anchor_soc"))
        pending_since = _parse_datetime(data.get("pending_anchor_since"))
        if (
            learner._active is None
            and pending is not None
            and ANCHOR_SOC_MIN <= pending <= ANCHOR_SOC_MAX
            and pending_since is not None
        ):
            learner._pending_anchor_soc = pending
            learner._pending_since = pending_since
        return learner
