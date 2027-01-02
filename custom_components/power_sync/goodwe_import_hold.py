"""Run a full-battery GoodWe home from the grid while import is negative.

This opt-in policy decides when the GoodWe EMS may hold a positive BuyPower
grid-import target instead of the ordinary zero-export curtailment. GoodWe
documents that BuyPower limits the MPPTs when solar is more than needed to buy
the target. The controllers own every register write and the restore record.

The target is a fixed ceiling, not a load estimate: the house cannot buy more
than it uses once the battery is full, and a target below the house load would
make the battery supply the difference.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any

from .const import (
    CONF_GOODWE_NEGATIVE_IMPORT_ENABLED,
    CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
)
from .solar_production import finite_number

_LOGGER = logging.getLogger(__name__)

_FULL_SOC_ENTER = 99.5
_FULL_SOC_STAY = 97.0
_MAX_TELEMETRY_AGE = timedelta(seconds=120)
_EMS_POWER_MAX_W = 32768
_MIN_TARGET_W = 500
# Time for the inverter to ramp before its telemetry is judged.
_SETTLE_SECONDS = 180
_FAILURE_BACKOFF_SECONDS = 1800
_RELEASE_RETRY_SECONDS = 60
# A price interval expires before the provider's next one has been fetched.
# A running hold waits this long for it instead of switching off and on.
_PRICE_GAP_SECONDS = 120
_PRICE_REFRESH_SECONDS = 30


class GoodWeImportHold:
    """Decide the import target and supervise the hold it starts."""

    def __init__(
        self,
        hass: Any,
        entry: Any,
        entry_data: dict[str, Any],
        *,
        allowed: Callable[[], bool],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.data = entry_data
        self._allowed = allowed
        self._monotonic = monotonic
        self._was_full = False
        self._started_at: float | None = None
        self._blocked_until = 0.0
        self._release_retry_at = 0.0
        self._negative_seen_at: float | None = None
        self._price_refresh_at = 0.0
        self._stopped = False

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(
            CONF_GOODWE_NEGATIVE_IMPORT_ENABLED,
            self.entry.data.get(CONF_GOODWE_NEGATIVE_IMPORT_ENABLED, False),
        ) is True

    @property
    def _controller(self) -> Any:
        return getattr(self.data.get("goodwe_coordinator"), "_controller", None)

    @property
    def owned_target_w(self) -> int:
        """Import target PowerSync still owes a restore for, else 0."""
        value = getattr(self._controller, "owned_import_target_w", 0)
        return value if type(value) is int else 0

    def _telemetry(self) -> dict[str, Any] | None:
        coordinator = self.data.get("goodwe_coordinator")
        data = getattr(coordinator, "data", None)
        if (
            getattr(coordinator, "last_update_success", False) is not True
            or not isinstance(data, dict)
            or data.get("telemetry_ready", True) is not True
        ):
            return None
        stamp = data.get("last_update")
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            return None
        age = datetime.now(timezone.utc) - stamp
        return data if timedelta(0) <= age <= _MAX_TELEMETRY_AGE else None

    def eligible(self) -> bool:
        """True when price and battery call for buying, whoever owns the EMS."""
        if not self._eligible_except_price():
            return False
        if self._price_calls_for_import():
            return True
        self._was_full = False
        return False

    def _price_calls_for_import(self) -> bool:
        # A timestamped current retail interval only; never a wholesale feed.
        price = self.data["solar_production_runtime"].price()
        now = self._monotonic()
        if price is not None:
            self._negative_seen_at = now if price < 0 else None
            return price < 0
        # Between two intervals the price is unknown. Only a hold that is
        # already running may bridge that gap, and only briefly.
        return bool(
            self.owned_target_w
            and self._negative_seen_at is not None
            and now - self._negative_seen_at <= _PRICE_GAP_SECONDS
        )

    def refresh_expired_price(self) -> None:
        """Ask for the next price interval when only the price is missing.

        The provider's own refresh timer is not aligned to price intervals, so
        an expired price could otherwise stay in place for most of the next one.
        """
        now = self._monotonic()
        if now < self._price_refresh_at or not self._eligible_except_price():
            return
        runtime = self.data["solar_production_runtime"]
        if runtime.price() is None:
            self._price_refresh_at = now + _PRICE_REFRESH_SECONDS
            runtime.request_current_price()
            if not self.owned_target_w:
                self._was_full = False  # A new hold needs a full battery.

    def _eligible_except_price(self) -> bool:
        runtime = self.data.get("solar_production_runtime")
        if self._stopped or not self.enabled or runtime is None or not self._allowed():
            return False
        if self._monotonic() < self._blocked_until:
            return False
        manager = getattr(runtime, "manager", None)
        if getattr(manager, "owns_control", False):
            return False  # Another PV stop already serves this price.
        if self.data.get("goodwe_curtail_export_uneconomic") is not True:
            return False  # Solar that can be sold is not stopped.
        if runtime.demand_protected():
            self._was_full = False
            return False
        data = self._telemetry()
        soc = finite_number(data.get("battery_level")) if data else None
        self._was_full = soc is not None and soc >= (
            _FULL_SOC_STAY if self._was_full else _FULL_SOC_ENTER
        )
        return self._was_full

    def _ceiling_w(self) -> int:
        """Largest import the inverter and the owner's own limits allow."""
        data = self._telemetry() or {}
        rated = finite_number(data.get("rated_power_w"))
        if rated is None or rated <= 0:
            return 0
        limits = [rated, _EMS_POWER_MAX_W]
        # Saved limits apply even when the optimizer is off and not loaded.
        configured = finite_number(self.entry.options.get(
            CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
            self.entry.data.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W),
        ))
        if configured is not None and configured >= 0:
            limits.append(configured)
        try:
            from .optimization.coordinator import _home_power_site_import_limit_w

            store = getattr(self.data.get("automation_store"), "_data", None) or {}
            mains = _home_power_site_import_limit_w(store.get("home_power_settings"))
            if mains is not None:
                limits.append(mains)
            optimizer = self.data.get("optimization_coordinator")
            if optimizer is not None:
                effective = optimizer._effective_charge_and_import_limits()[1]
                if effective is not None:
                    limits.append(effective)
        except Exception as err:  # noqa: BLE001 - never import past an unknown limit
            _LOGGER.warning("GoodWe negative import: import limits unavailable: %s", err)
            return 0
        ceiling = int(min(limits))
        return ceiling if ceiling >= _MIN_TARGET_W else 0

    def target_w(self) -> int:
        """Return the BuyPower target to hold now, or 0 for none."""
        if not self.eligible():
            return 0
        if self._ineffective():
            self.failed("the battery is supplying the house or power is still exported")
            return 0
        return self._ceiling_w()

    def _ineffective(self) -> bool:
        if (
            not self.owned_target_w
            or self._started_at is None
            or self._monotonic() - self._started_at < _SETTLE_SECONDS
        ):
            return False
        data = self._telemetry() or {}
        battery_kw = finite_number(data.get("battery_power"))
        grid_kw = finite_number(data.get("grid_power"))
        return (battery_kw is not None and battery_kw > 0.5) or (
            grid_kw is not None and grid_kw < -0.25
        )

    def started(self) -> None:
        if self._started_at is None:
            self._started_at = self._monotonic()
            _LOGGER.info(
                "GoodWe negative import: holding up to %dW of grid import with a full battery",
                self.owned_target_w,
            )

    def failed(self, reason: str) -> None:
        """Use ordinary curtailment for a while after an unsuccessful hold."""
        self._blocked_until = self._monotonic() + _FAILURE_BACKOFF_SECONDS
        self._started_at = None
        self._was_full = False
        _LOGGER.warning(
            "GoodWe negative import stopped for %d minutes: %s",
            _FAILURE_BACKOFF_SECONDS // 60, reason,
        )

    async def switch(self, target_w: int) -> bool | None:
        """Release a hold that no longer matches the wanted target.

        Returns None when nothing changes, True when the next curtailment
        command may start afresh, and False when the release is unconfirmed.
        """
        if self.owned_target_w == target_w:
            return None
        controller = self._controller
        if getattr(controller, "_grid_export_state_saved", False):
            if not await controller.restore():
                return False
        self._started_at = None
        return True

    async def release(self) -> bool:
        """Restore the saved EMS settings; an unfinished restore stays owned."""
        if not self.owned_target_w:
            return True
        if not await self._controller.restore():
            self._release_retry_at = self._monotonic() + _RELEASE_RETRY_SECONDS
            _LOGGER.warning("GoodWe negative import: restore not confirmed; it will be retried")
            return False
        self._started_at = None
        _LOGGER.info("GoodWe negative import ended: EMS settings restored")
        return True

    async def shutdown(self) -> bool:
        """Restore before unload or exit: the inverter keeps its last mode.

        No new hold starts afterwards. An unconfirmed restore stays due, so
        the periodic check keeps retrying while the entry remains loaded.
        """
        self._stopped = True
        return await self.release()

    def release_due(self) -> bool:
        """True when an owned hold has lost its price, battery or permission."""
        return bool(
            self.owned_target_w
            and self._monotonic() >= self._release_retry_at
            and not self.target_w()
        )
