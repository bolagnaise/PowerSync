"""A verified optimizer native-tariff export keeps the 20-minute anti-thrash hold.

Ticket 206: Automatic exports on the native Tariff route stopped whenever one
fresh solve preferred self-consumption, then restarted five minutes later with
a multi-minute ramp, because the native status callback always cleared the
commitment flag the optimizer hold relies on.
"""
import ast
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).parents[1] / "custom_components/power_sync/__init__.py"


def _helper():
    source = SOURCE.read_text()
    tree = ast.parse(source)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                and n.name == "_native_max_commitment_eligible")
    namespace = {"Any": Any}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_native_max_commitment_eligible"]


ACTIVE = {"phase": "active", "active": True}


def test_verified_optimizer_export_is_commitment_eligible():
    assert _helper()(ACTIVE, "discharge", "optimizer", False) is True


def test_unverified_manual_low_soc_and_charge_episodes_stay_ineligible():
    eligible = _helper()
    for phase in ("prepared", "applying", "restoring", "settling", "restored", None):
        assert eligible({"phase": phase, "active": False}, "discharge", "optimizer", False) is False
    assert eligible(ACTIVE, "discharge", "user", False) is False
    assert eligible(ACTIVE, "discharge", "optimizer", True) is False
    assert eligible(ACTIVE, "charge", "optimizer", False) is False


def test_native_status_callback_uses_the_eligibility_helper():
    source = SOURCE.read_text()
    start = source.index("        async def changed(status):")
    body = source[start:source.index("        journal = await _native_max_store", start)]
    assert "commitment_eligible=False" not in body
    assert "commitment_eligible=_native_max_commitment_eligible(" in body
    assert 'bool(_native_max_context.get("low_soc_export"))' in body
