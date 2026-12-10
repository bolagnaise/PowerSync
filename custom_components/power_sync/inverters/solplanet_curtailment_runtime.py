"""Serialized price-driven control of a Solplanet meter."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from typing import Any


class LazyMeterOwner:
    """Resolve the live meter only when control or recovery needs it."""

    def __init__(self, store: Any, resolve: Callable[[], Any]) -> None:
        self._store = store
        self._resolve = resolve

    async def curtail(self, authorize: Callable[[], Awaitable[None]]) -> None:
        await self._resolve().curtail(authorize)

    async def restore(
        self, authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        saved = await self._store.async_load()
        if saved is None or saved == {}:
            return True
        return await self._resolve().restore(authorize=authorize)


class SolplanetCurtailmentRuntime:
    """Reconcile a price decision with durable meter ownership."""

    def __init__(
        self,
        owner: Any,
        *,
        allowed: Callable[[], bool],
        uneconomic: Callable[[float, bool], bool],
        changed: Callable[[str, bool], None],
    ) -> None:
        self._owner = owner
        self._allowed = allowed
        self._uneconomic = uneconomic
        self._changed = changed
        self._lock = asyncio.Lock()
        self._epoch = 0
        self._stopping = False
        self._active_price = False
        self._recovery_required = True

    def invalidate(self) -> None:
        """Fence decisions while a newer price is being retrieved."""
        self._epoch += 1

    async def check(self, feedin_price: float | None) -> None:
        """Apply the newest available price, without treating missing data as zero."""
        self._epoch += 1
        epoch = self._epoch
        async with self._lock:
            if epoch != self._epoch or self._stopping:
                return
            if (
                isinstance(feedin_price, bool)
                or not isinstance(feedin_price, (float, int))
                or not math.isfinite(feedin_price)
            ):
                self._changed("pending", self._active_price)
                raise ValueError("Solplanet curtailment requires a valid feed-in price")
            if not self._allowed():
                return
            async def authorize() -> None:
                if epoch != self._epoch or self._stopping or not self._allowed():
                    raise ValueError("Solplanet curtailment authorization changed")

            recovered = False
            if self._recovery_required:
                self._changed("pending", False)
                if not await self._owner.restore(authorize=authorize):
                    raise ValueError("Solplanet meter restoration was not confirmed")
                self._recovery_required = False
                recovered = True
                if epoch != self._epoch or self._stopping or not self._allowed():
                    return
            self._active_price = self._uneconomic(-feedin_price, self._active_price)
            self._changed("pending", self._active_price)
            if self._active_price:
                self._recovery_required = True
                await self._owner.curtail(authorize)
                self._recovery_required = False
                if epoch == self._epoch and not self._stopping:
                    self._changed("curtailed", True)
            else:
                if not recovered:
                    self._recovery_required = True
                    if not await self._owner.restore(authorize=authorize):
                        raise ValueError("Solplanet meter restoration was not confirmed")
                    self._recovery_required = False
                if epoch == self._epoch and not self._stopping:
                    self._changed("normal", False)

    async def restore(self, *, stop: bool = False) -> bool:
        """Fence pending decisions and restore only PowerSync-owned settings."""
        self._epoch += 1
        if stop:
            self._stopping = True
        async with self._lock:
            self._changed("pending", False)
            self._recovery_required = True
            try:
                if not await self._owner.restore():
                    raise ValueError("Solplanet meter restoration was not confirmed")
            except BaseException:
                if stop:
                    self._stopping = False
                raise
            self._recovery_required = False
            self._active_price = False
            self._changed("normal", False)
            return True
