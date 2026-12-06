"""GoodWe Home Assistant profile controls must reach the GoodWe backend.

The ``goodwe_ha`` connection profile controls the upstream GoodWe integration's
EMS entities and stores no ``CONF_GOODWE_HOST``. Service handlers and HTTP views
that detected GoodWe from that host key routed restore, self-consumption,
backup-reserve and manual force commands into the Tesla fallback, which only
logged "Missing Tesla site ID or token". The optimizer's export command still
reached GoodWe through its coordinator, so after an export window the inverter
stayed in the forced EMS mode until the user re-selected ``auto`` by hand.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_power_sync_function, load_real_power_sync_const

INIT_PATH = (
    Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"
)

CONTROL_FUNCTIONS = {
    "handle_force_discharge",
    "handle_force_charge",
    "handle_restore_normal",
    "handle_set_self_consumption",
    "handle_set_autonomous",
    "handle_set_backup_reserve",
}


def _routing_namespace():
    const = load_real_power_sync_const()
    namespace = {
        name: getattr(const, name)
        for name in dir(const)
        if name.startswith(("CONF_", "BATTERY_SYSTEM_"))
    }
    namespace["_get_neovolt_entry_ids"] = lambda *_args, **_kwargs: []
    load_power_sync_function("_active_battery_system", namespace)
    load_power_sync_function("_entry_is_goodwe", namespace)
    return namespace


def _entry(namespace, data, options=None):
    return SimpleNamespace(entry_id="entry", data=dict(data), options=dict(options or {}))


def _goodwe_ha_entry(namespace):
    """Config entry shape created by the GoodWe Home Assistant profile."""
    return _entry(
        namespace,
        {
            namespace["CONF_BATTERY_SYSTEM"]: namespace["BATTERY_SYSTEM_GOODWE"],
            namespace["CONF_BATTERY_CONNECTION_PROFILE"]: "goodwe_ha",
            namespace["CONF_GOODWE_EMS_ENTITY_PREFIX"]: "goodwe",
            namespace["CONF_GOODWE_EMS_CONTROL_MODE"]: "entity",
        },
    )


def _is_goodwe_assignments():
    """Yield (function name, value expression) for every ``is_goodwe = ...``."""
    tree = ast.parse(INIT_PATH.read_text(), filename=str(INIT_PATH))
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "is_goodwe"
            ):
                # Report the innermost function that owns the assignment.
                owner = min(
                    (
                        candidate
                        for candidate in ast.walk(function)
                        if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and candidate.lineno <= node.lineno <= candidate.end_lineno
                    ),
                    key=lambda candidate: candidate.end_lineno - candidate.lineno,
                )
                if owner is function:
                    yield function.name, node.value


def _evaluate(expression, namespace, entry):
    hass = SimpleNamespace(data={})
    scope = dict(namespace)
    scope.update(
        entry=entry,
        hass=hass,
        self=SimpleNamespace(_hass=hass),
        active_battery_system=namespace["_active_battery_system"](entry, hass),
    )
    code = compile(ast.Expression(body=expression), str(INIT_PATH), "eval")
    return eval(code, scope)  # noqa: S307 - evaluates real product source


def test_every_goodwe_control_route_selects_goodwe_for_the_ha_profile():
    namespace = _routing_namespace()
    entry = _goodwe_ha_entry(namespace)
    assignments = list(_is_goodwe_assignments())
    owners = {name for name, _expression in assignments}

    # The routes the reporter hit (restore, self-consumption, backup reserve)
    # and the other manual controls must all be covered by this scan.
    assert CONTROL_FUNCTIONS <= owners

    misrouted = [
        f"{name} (line {expression.lineno})"
        for name, expression in assignments
        if _evaluate(expression, namespace, entry) is not True
    ]
    assert misrouted == []


def test_goodwe_ha_profile_has_no_host_so_host_presence_cannot_identify_it():
    namespace = _routing_namespace()
    entry = _goodwe_ha_entry(namespace)

    assert namespace["CONF_GOODWE_HOST"] not in entry.data
    assert namespace["_entry_is_goodwe"](entry, SimpleNamespace(data={})) is True


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        # Legacy direct entries predate CONF_BATTERY_SYSTEM: the host still
        # identifies them, exactly as setup resolves them.
        ({"goodwe_host": "192.0.2.10"}, {}, True),
        # Explicit direct-IP profile.
        (
            {
                "battery_system": "goodwe",
                "battery_connection_profile": "goodwe_direct",
                "goodwe_host": "192.0.2.10",
            },
            {},
            True,
        ),
        # A stale GoodWe host after switching brands must not steal controls.
        (
            {"battery_system": "tesla", "goodwe_host": "192.0.2.10"},
            {},
            False,
        ),
        # Options override data, as in setup.
        ({"battery_system": "tesla"}, {"battery_system": "goodwe"}, True),
        ({}, {}, False),
    ],
)
def test_goodwe_routing_matches_setup_brand_resolution(data, options, expected):
    namespace = _routing_namespace()
    entry = _entry(namespace, data, options)
    hass = SimpleNamespace(data={})

    assert namespace["_entry_is_goodwe"](entry, hass) is expected
    assert (
        namespace["_active_battery_system"](entry, hass)
        == namespace["BATTERY_SYSTEM_GOODWE"]
    ) is expected


def test_no_control_path_detects_goodwe_from_host_presence():
    """Host presence may configure a direct client but never pick the backend."""
    tree = ast.parse(INIT_PATH.read_text(), filename=str(INIT_PATH))
    offenders = []
    for node in ast.walk(tree):
        tests = []
        if isinstance(node, (ast.If, ast.IfExp, ast.While)):
            tests.append(node.test)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "bool"
        ):
            tests.extend(node.args)
        for test in tests:
            for inner in ast.walk(test):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "get"
                    and inner.args
                    and isinstance(inner.args[0], ast.Name)
                    and inner.args[0].id == "CONF_GOODWE_HOST"
                ):
                    offenders.append(inner.lineno)
    assert offenders == []
