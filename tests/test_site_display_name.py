"""The app's site name saves to entry options without a reload."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


def _module():
    source = (ROOT / "site_display_name.py").read_text()
    tree = ast.parse(source)
    tree.body = [
        node for node in tree.body
        if not isinstance(node, (ast.Import, ast.ImportFrom))
        or (isinstance(node, ast.Import) and node.names[0].name == "unicodedata")
        or (isinstance(node, ast.ImportFrom) and node.module == "typing")
    ]
    namespace = {
        "HomeAssistantView": object,
        "DOMAIN": "power_sync",
        "web": SimpleNamespace(json_response=lambda body, status=200: SimpleNamespace(body=body, status=status)),
    }
    exec(compile(tree, "site_display_name.py", "exec"), namespace)
    return namespace


class Request:
    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


def _view(options=None, *, loaded=True):
    ns = _module()
    entry = SimpleNamespace(entry_id="e1", options=dict(options or {"keep": 1}))
    unloaded = SimpleNamespace(entry_id="old", options={"site_display_name": "Stale"})
    updates = []

    def update(target, *, options):
        updates.append(dict(options))
        target.options = options

    hass = SimpleNamespace(
        data={"power_sync": {"e1": {}} if loaded else {}},
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [unloaded, entry],
            async_update_entry=update,
        ),
    )
    return ns["SiteDisplayNameView"](hass), entry, hass, updates


def test_normalize_trims_collapses_and_limits():
    normalize = _module()["normalize_site_display_name"]
    assert normalize("  Beach   House \n") == "Beach House"
    assert normalize("") == ""
    assert normalize(None) == ""
    assert normalize("x" * 40) == "x" * 40
    for bad in ("x" * 41, 12, "Bad\x00name", ["Home"]):
        with pytest.raises(ValueError):
            normalize(bad)


def test_post_saves_without_reload_and_keeps_other_options():
    view, entry, hass, updates = _view()
    response = asyncio.run(view.post(Request({"site_name": "  Beach House "})))
    assert response.status == 200
    assert response.body["site_name"] == "Beach House"
    assert entry.options == {"keep": 1, "site_display_name": "Beach House"}
    assert hass.data["power_sync"]["e1"]["_skip_reload"] is True
    assert asyncio.run(view.get(None)).body["site_name"] == "Beach House"

    # Saving the same name again writes nothing.
    hass.data["power_sync"]["e1"].pop("_skip_reload")
    asyncio.run(view.post(Request({"site_name": "Beach House"})))
    assert len(updates) == 1 and "_skip_reload" not in hass.data["power_sync"]["e1"]


def test_blank_name_clears_and_bad_requests_change_nothing():
    view, entry, _hass, updates = _view({"keep": 1, "site_display_name": "Home"})
    assert asyncio.run(view.post(Request({"site_name": "   "}))).body["site_name"] == ""
    assert entry.options == {"keep": 1}
    for payload in ({}, {"site_name": 5}, {"site_name": "y" * 41}, ["Home"]):
        response = asyncio.run(view.post(Request(payload)))
        assert response.status == 400 and response.body["success"] is False
    assert len(updates) == 1


def test_missing_entry_is_404():
    view, _entry, _hass, _updates = _view(loaded=False)
    assert asyncio.run(view.get(None)).status == 404
    assert asyncio.run(view.post(Request({"site_name": "Home"}))).status == 404
