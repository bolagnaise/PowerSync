"""Shared pytest hygiene for PowerSync unit tests."""

from __future__ import annotations

import contextlib
import ast
import copy
from functools import lru_cache
from pathlib import Path
import sys

import pytest


_MISSING = object()


@lru_cache(maxsize=16)
def _source_node_index(path, source):
    """Index each source version once; cached nodes must remain private."""
    nodes = {}
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nodes.setdefault(node.name, node)
    return nodes


def load_source_node(path, name, *, parent=None):
    """Return an independent real-source AST node without reparsing its file.

    Read on every call and key the bounded cache by exact content, so edits
    (even same-size edits with unchanged timestamps) cannot return stale code.
    Copy only the selected subtree: tests may strip imports, decorators or
    annotations without changing another test's view of the product source.
    ``parent`` restricts selection to a named function/class's direct body.
    """
    path = Path(path).resolve()
    nodes = _source_node_index(str(path), path.read_text())
    if parent is None:
        node = nodes[name]
    else:
        node = next(node for node in nodes[parent].body
                    if getattr(node, "name", None) == name)
    return copy.deepcopy(node)


def load_source_nodes(path, names, *, parent=None):
    """Return independent copies of each named node present, in source order.

    Like ``load_source_node`` but for several names at once; names that are not
    present are skipped. ``parent`` restricts selection to that function or
    class's direct body, otherwise top-level and nested definitions are both
    searched in ``ast.walk`` order (first match per name).
    """
    path = Path(path).resolve()
    nodes = _source_node_index(str(path), path.read_text())
    wanted = set(names)
    if parent is not None:
        return [copy.deepcopy(node) for node in nodes[parent].body
                if getattr(node, "name", None) in wanted]
    return [copy.deepcopy(nodes[name]) for name in names if name in nodes]


@lru_cache(maxsize=16)
def _source_name_ids(path, source):
    return frozenset(node.id for node in ast.walk(ast.parse(source, filename=path))
                     if isinstance(node, ast.Name))


def source_name_ids(path):
    """Return every ``ast.Name`` identifier used in a source file (cached by content)."""
    path = Path(path).resolve()
    return _source_name_ids(str(path), path.read_text())


@contextlib.contextmanager
def pin_power_sync_clock(*modules, **clock):
    """Pin dt helpers on every live ``power_sync`` ``dt_util`` binding.

    Several test modules install their own ``homeassistant.util.dt`` stub at
    import time, so whichever module pytest collects last wins and the rest
    silently inherit a foreign clock -- a frozen 2026-07-08 in one file, a live
    wall clock offset by +10h in another.  Pinning per test, against the module
    objects the product code actually holds, makes each file's clock
    independent of collection order.

    ``modules`` names extra modules to pin explicitly.  A test file that holds
    its own reference to a product module needs this: a later file can swap the
    ``sys.modules`` entry, leaving that reference live but unreachable from the
    scan below.
    """
    targets = []
    seen = set()
    candidates = list(modules)
    candidates += [m for n, m in list(sys.modules.items()) if n.startswith("power_sync")]
    for module in candidates:
        dt_module = getattr(module, "dt_util", None)
        if dt_module is None or id(dt_module) in seen:
            continue
        seen.add(id(dt_module))
        targets.append(dt_module)

    saved = [
        (target, {key: getattr(target, key, _MISSING) for key in clock})
        for target in targets
    ]
    for target in targets:
        for key, value in clock.items():
            setattr(target, key, value)
    try:
        yield
    finally:
        for target, previous in saved:
            for key, value in previous.items():
                if value is _MISSING:
                    delattr(target, key)
                else:
                    setattr(target, key, value)


@contextlib.contextmanager
def pinned_sys_modules(mapping):
    """Reinstate this test module's stub tree for the duration of one test.

    Product code imports some helpers lazily inside a function (the recorder,
    for one), so it resolves ``sys.modules`` at call time and picks up whatever
    stub tree was installed last -- not the one its own test file built.
    """
    saved = {name: sys.modules.get(name, _MISSING) for name in mapping}
    sys.modules.update(mapping)
    try:
        yield
    finally:
        for name, previous in saved.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


@pytest.fixture(autouse=True)
def restore_real_power_sync_const():
    """Prevent module-level const stubs leaking into unrelated tests."""
    const_module = sys.modules.get("power_sync.const")
    if const_module is not None and not getattr(const_module, "__file__", None):
        sys.modules.pop("power_sync.const", None)

    aiohttp_module = sys.modules.get("aiohttp")
    if (
        aiohttp_module is not None
        and not getattr(aiohttp_module, "__file__", None)
        and not hasattr(aiohttp_module, "ClientSession")
    ):
        sys.modules.pop("aiohttp", None)

    yield


@pytest.fixture(autouse=True)
def reset_learned_battery_acceptance():
    """Keep learned battery acceptance from leaking between tests."""
    def reset():
        for name, module in list(sys.modules.items()):
            if name.endswith("solar_surplus_config"):
                reset_fn = getattr(module, "reset_battery_acceptance", None)
                if callable(reset_fn):
                    reset_fn()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def complete_ha_storage_stub(monkeypatch):
    """Give lightweight HA Store fakes the async persistence API used by EV fences."""
    storage = sys.modules.get("homeassistant.helpers.storage")
    store_type = getattr(storage, "Store", None)
    if store_type is None or hasattr(store_type, "async_load"):
        return

    async def load(store):
        return getattr(store, "_test_value", None)

    async def save(store, value):
        store._test_value = value

    monkeypatch.setattr(store_type, "async_load", load, raising=False)
    monkeypatch.setattr(store_type, "async_save", save, raising=False)


def load_power_sync_function(name, namespace, path=None):
    """Exec one real ``__init__.py`` function (by AST) into ``namespace``."""
    import ast
    import pathlib

    path = path or pathlib.Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"
    node = load_source_node(path, name)
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(path), "exec",
                 flags=__import__("__future__").annotations.compiler_flag), namespace)
    return namespace[name]


def seed_powerwall_store_closures(namespace, *, hass, entry, domain="power_sync"):
    """Seed the setup-scope names Powerwall persistence closures resolve at call time.

    Since v2.12.15xx Tesla store writes go through ``_update_powerwall_store``
    guarded by ``_command_generation`` and ``_local_powerwall_generation_current``.
    Missing names are swallowed by handler ``except Exception`` blocks, so seed
    the real helpers rather than letting a probe silently no-op.
    """
    import asyncio

    namespace.setdefault("asyncio", asyncio)
    namespace.setdefault("DOMAIN", domain)
    namespace.setdefault("_command_generation", [0])
    namespace.setdefault("_tesla_reserve_generation", [0])
    namespace.setdefault("_local_powerwall_runtime", hass.data.get(domain, {}).get(entry.entry_id))
    if "_update_powerwall_store" not in namespace:
        load_power_sync_function("_update_powerwall_store", namespace)
    if "_local_powerwall_generation_current" not in namespace:
        load_power_sync_function("_local_powerwall_generation_current", namespace)
    return namespace


def real_tesla_ble_helpers():
    """Return the real ``tesla_ble`` helpers, bound to the real ``const`` values.

    ``tesla_ble.py`` only needs stdlib plus literal ``TESLA_BLE_*`` constants,
    so exec-namespace tests should seed these instead of hand-written stubs.
    """
    import ast
    import pathlib

    component = pathlib.Path(__file__).resolve().parents[1] / "custom_components/power_sync"
    namespace = {}
    for node in ast.parse((component / "const.py").read_text()).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id.startswith("TESLA_BLE_")):
            namespace[node.targets[0].id] = ast.literal_eval(node.value)
    path = component / "tesla_ble.py"
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body
                 if not (isinstance(node, ast.ImportFrom) and node.level)]
    exec(compile(tree, str(path), "exec"), namespace)
    return {node.name: namespace[node.name] for node in tree.body
            if isinstance(node, ast.FunctionDef)}


def load_real_power_sync_const(name="_power_sync_real_const"):
    """Exec the real ``const.py`` without the HA-stubbed ``power_sync`` package.

    ``const.py`` is no longer standalone: it imports ``.registry_compat``
    (stdlib-only). Load it inside a throwaway package rooted at the component
    so the relative import resolves to the real file, then drop the package.
    """
    import importlib.util
    import pathlib
    import types

    component = pathlib.Path(__file__).resolve().parents[1] / "custom_components/power_sync"
    package = types.ModuleType(name)
    package.__path__ = [str(component)]
    previous = {key: sys.modules.get(key, _MISSING) for key in (name, f"{name}.const", f"{name}.registry_compat")}
    sys.modules[name] = package
    try:
        spec = importlib.util.spec_from_file_location(f"{name}.const", component / "const.py")
        const = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = const
        spec.loader.exec_module(const)
        return const
    finally:
        for key, value in previous.items():
            if value is _MISSING:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def load_power_sync_submodule(relative, package="_power_sync_isolated"):
    """Import a real ``power_sync`` submodule inside a throwaway package.

    ``relative`` is a dotted path such as ``"optimization.solar_export"``.
    The synthetic packages stay registered so lazy relative imports inside the
    module (``from ..licensing.guard import fenced_call``) resolve to the real
    files at call time instead of failing with "no known parent package".
    """
    import importlib
    import pathlib
    import types

    component = pathlib.Path(__file__).resolve().parents[1] / "custom_components/power_sync"
    # Parent packages are synthetic so their HA-importing ``__init__`` never runs;
    # sibling packages reached by relative import (``..licensing``) load for real.
    parts = relative.split(".")[:-1]
    for depth in range(len(parts) + 1):
        name = ".".join([package, *parts[:depth]])
        if name not in sys.modules:
            module = types.ModuleType(name)
            module.__path__ = [str(component.joinpath(*parts[:depth]))]
            sys.modules[name] = module
    return importlib.import_module(f"{package}.{relative}")


_PROTO_SCALARS = {"bool": 8, "float": 2, "string": 9, "int32": 5}


@pytest.fixture
def protobuf_reference():
    """Encode text-format messages against a small proto3 reference schema.

    Built with the protobuf runtime instead of protoc, so wire-format
    fixture checks always run. ``schema`` maps a message name to
    ``(field, number, type)`` or ``(field, number, type, flag)`` tuples where
    ``type`` is a scalar name or another message name and ``flag`` is
    ``"repeated"`` or a oneof name.
    """
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, text_format

    def encode(schema, message, text):
        file = descriptor_pb2.FileDescriptorProto(name="ref.proto", package="ref", syntax="proto3")
        for name, fields in schema.items():
            proto = file.message_type.add(name=name)
            oneofs = []
            for spec in fields:
                field_name, number, kind = spec[:3]
                flag = spec[3] if len(spec) > 3 else None
                field = proto.field.add(name=field_name, number=number, json_name=field_name)
                field.label = 3 if flag == "repeated" else 1
                if kind in _PROTO_SCALARS:
                    field.type = _PROTO_SCALARS[kind]
                else:
                    field.type, field.type_name = 11, f".ref.{kind}"
                if flag not in (None, "repeated"):
                    if flag not in oneofs:
                        oneofs.append(flag)
                        proto.oneof_decl.add(name=flag)
                    field.oneof_index = oneofs.index(flag)
        pool = descriptor_pool.DescriptorPool()
        pool.Add(file)
        value = message_factory.GetMessageClass(pool.FindMessageTypeByName(f"ref.{message}"))()
        text_format.Parse(text, value)
        return value.SerializeToString().hex()

    return encode
