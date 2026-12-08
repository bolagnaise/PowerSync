"""Action responses for the force charge and force discharge services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any


def with_force_response(
    handler: Callable[[Any], Awaitable[dict[str, Any] | None]],
    state: dict[str, Any],
) -> Callable[[Any], Awaitable[dict[str, Any] | None]]:
    """Return a dictionary whenever the caller asked for a response.

    Most battery branches return None, which Home Assistant rejects for a
    response call. A branch that starts a force window sets a new ``expires_at``;
    a refused or failed command clears it or leaves an older window untouched.
    """

    @wraps(handler)
    async def _handle(call: Any) -> dict[str, Any] | None:
        previous_expiry = state.get("expires_at")
        result = await handler(call)
        if isinstance(result, dict) or not getattr(call, "return_response", False):
            return result
        expiry = state.get("expires_at")
        if state.get("active") and expiry is not None and expiry is not previous_expiry:
            return {"success": True, "error": None}
        return {
            "success": False,
            "error": "The force command was not confirmed; check the Home Assistant log",
        }

    return _handle
