"""Repairs notice telling owners on orjson-era Home Assistant cores to update."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"


@pytest.fixture
def notice(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "ps_ha_security_notice", COMPONENT / "ha_security_notice.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    calls = []
    registry = SimpleNamespace(
        IssueSeverity=SimpleNamespace(CRITICAL="critical"),
        async_create_issue=lambda *args, **kwargs: calls.append(("create", args, kwargs)),
        async_delete_issue=lambda *args, **kwargs: calls.append(("delete", args, kwargs)),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.issue_registry", registry)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", SimpleNamespace(issue_registry=registry))
    return module, calls


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2026.12.1", True),
        ("2026.12.0b3", True),
        ("2026.11.4", True),
        ("2024.8.0", True),
        ("2026.12.2", False),
        ("2026.12.3", False),
        ("2027.1.0.dev20261220", False),
        ("2027.1", False),
        ("", False),
        ("unknown", False),
    ],
)
def test_only_known_affected_cores_need_update(notice, version, expected):
    module, _ = notice
    assert module.needs_update(version) is expected


def test_affected_core_raises_critical_notice_and_fixed_core_clears_it(notice):
    module, calls = notice
    hass = object()

    assert module.async_check_core_security(hass, "2026.12.1") is True
    kind, args, kwargs = calls[-1]
    assert kind == "create"
    assert args == (hass, "power_sync", "home_assistant_orjson_update")
    assert kwargs["severity"] == "critical"
    assert kwargs["is_fixable"] is False
    assert kwargs["translation_key"] == "home_assistant_orjson_update"
    assert kwargs["translation_placeholders"] == {"version": "2026.12.1"}

    assert module.async_check_core_security(hass, "2026.12.2") is False
    assert calls[-1] == ("delete", (hass, "power_sync", "home_assistant_orjson_update"), {})


def test_notice_text_exists_and_names_its_placeholder():
    for path in ("strings.json", "translations/en.json"):
        issue = json.loads((COMPONENT / path).read_text())["issues"]["home_assistant_orjson_update"]
        assert "2026.12.2" in issue["title"]
        assert "{version}" in issue["description"]


def test_startup_check_cannot_block_setup():
    source = (COMPONENT / "__init__.py").read_text()
    setup = source[source.index("async def async_setup(hass: HomeAssistant, config: dict)"):]
    guarded = setup[: setup.index("await async_get_notification_preferences(hass)")]
    assert "async_check_core_security(hass)" in guarded
    assert "except Exception:" in guarded
