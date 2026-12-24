"""Ticket 480: Home Assistant serializes the data of every service call."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"


def _assigned(path, name):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.unparse(node.value)
    raise AssertionError(f"{name} is not assigned")


def test_internal_service_tokens_are_json_serializable():
    """object() broke the recorder and websocket event forwarding."""
    for path, name in (
        (ROOT / "optimization" / "battery_controller.py", "_TESLA_IDLE_RESERVE_TOKEN"),
        (ROOT / "__init__.py", "_hold_soc_transition_token"),
    ):
        assert _assigned(path, name) == "secrets.token_hex(16)"
