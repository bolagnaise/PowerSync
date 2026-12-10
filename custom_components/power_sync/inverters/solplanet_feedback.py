"""Live PV headroom tracking for a PowerSync-owned Solplanet export."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging


_LOGGER = logging.getLogger(__name__)
INITIAL_RESERVE_W = 200
PV_MARGIN_W = 50
STEP_W = 200
RAMP_W = 250
SETTLE_SECONDS = 60
PROBE_INTERVAL_SECONDS = 300
MAX_SAMPLE_AGE_SECONDS = 150
CHANGE_TOLERANCE_W = 100
LOW_SOLAR_THRESHOLD_W = 200
# Default assumed AC/DC conversion efficiency; configurable per Solplanet entry.
INVERTER_EFFICIENCY = 0.94


@dataclass(frozen=True)
class ExportSample:
    solar_w: float
    battery_w: float
    reported_at: datetime


class SolplanetExportFeedback:
    """Conservatively adjust discharge and periodically test for curtailed PV."""

    def __init__(
        self, inverter_limit_w: float, efficiency: float = INVERTER_EFFICIENCY,
    ) -> None:
        self.inverter_limit_w = inverter_limit_w
        # The AC rating caps output, so the DC input from PV plus battery can
        # be higher by the conversion loss.
        self.dc_capacity_w = inverter_limit_w / efficiency
        self.settle_after: datetime | None = None
        self.next_probe_at: datetime | None = None
        self.last_sample_at: datetime | None = None
        self.probe_baseline: ExportSample | None = None
        self.probe_wait_samples = 0

    def initial_limit(
        self, requested_w: float, sample: ExportSample | None, *, bypass: bool = False,
    ) -> int:
        if bypass:
            return max(0, int(requested_w))
        solar_w = sample.solar_w if sample else 0
        return max(0, int(min(
            requested_w, self.dc_capacity_w - solar_w - INITIAL_RESERVE_W,
        )))

    def schedule_written(self, now: datetime) -> None:
        self.settle_after = now + timedelta(seconds=SETTLE_SECONDS)
        if self.next_probe_at is None:
            self.next_probe_at = now + timedelta(seconds=PROBE_INTERVAL_SECONDS)
        self.probe_baseline = None
        self.probe_wait_samples = 0

    def propose(
        self,
        sample: ExportSample,
        now: datetime,
        current_w: int,
        requested_w: float,
        *,
        bypass: bool = False,
    ) -> tuple[int, str] | None:
        if self.last_sample_at is not None and sample.reported_at <= self.last_sample_at:
            return None
        if self.settle_after is not None and sample.reported_at < self.settle_after:
            return None

        if bypass:
            target = max(0, int(requested_w))
            if target != current_w:
                return target, "low_solar"
            self.probe_baseline = None
            self.probe_wait_samples = 0
            self.last_sample_at = sample.reported_at
            return None

        solar_w = sample.solar_w
        if self.probe_baseline is not None:
            solar_w = max(solar_w, self.probe_baseline.solar_w)
        ceiling = max(0, int(min(
            requested_w, self.dc_capacity_w - solar_w - PV_MARGIN_W,
        )))
        if ceiling < current_w - CHANGE_TOLERANCE_W:
            return ceiling, "adjust"
        if self.probe_baseline is not None:
            if sample.battery_w > self.probe_baseline.battery_w - 200:
                self.last_sample_at = sample.reported_at
                self.probe_wait_samples += 1
                if self.probe_wait_samples >= 3:
                    _LOGGER.warning(
                        "Solplanet PV probe could not confirm a battery power decrease; "
                        "holding the reduced limit until the next sample"
                    )
                    self.probe_baseline = None
                    self.probe_wait_samples = 0
                return None
            target = min(ceiling, current_w + RAMP_W)
            return target, "finish_probe"
        if (
            self.next_probe_at is not None
            and now >= self.next_probe_at
            and current_w >= STEP_W + CHANGE_TOLERANCE_W
            and sample.battery_w >= current_w - STEP_W
        ):
            return current_w - STEP_W, "probe"
        if ceiling > current_w + CHANGE_TOLERANCE_W:
            return min(ceiling, current_w + RAMP_W), "adjust"
        self.last_sample_at = sample.reported_at
        return None

    def applied(
        self, sample: ExportSample, now: datetime, kind: str, *, wrote: bool,
    ) -> None:
        self.last_sample_at = sample.reported_at
        if kind == "probe" and wrote:
            self.probe_baseline = sample
            self.probe_wait_samples = 0
            self.next_probe_at = now + timedelta(seconds=PROBE_INTERVAL_SECONDS)
        elif self.probe_baseline is not None:
            self.probe_baseline = None
            self.probe_wait_samples = 0
        if wrote:
            self.settle_after = now + timedelta(seconds=SETTLE_SECONDS)
