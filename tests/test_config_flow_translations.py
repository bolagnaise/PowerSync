"""Every config/options flow screen, error and abort shown must have English text."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
SOURCE = (ROOT / "config_flow.py").read_text()
EN = json.loads((ROOT / "translations" / "en.json").read_text())
OPTIONS_START = SOURCE.index("\nclass PowerSyncOptionsFlow")
FLOWS = {"config": SOURCE[:OPTIONS_START], "options": SOURCE[OPTIONS_START:]}


def _literals(pattern: str, text: str) -> set[str]:
    return set(re.findall(pattern, text))


@pytest.mark.parametrize("flow", sorted(FLOWS))
def test_every_raised_error_has_text(flow):
    keys = _literals(r'errors\[[^\]]+\]\s*=\s*"([a-z0-9_]+)"', FLOWS[flow])
    missing = sorted(keys - set(EN[flow].get("error", {})))
    assert not missing, missing


@pytest.mark.parametrize("flow", sorted(FLOWS))
def test_every_abort_reason_has_text(flow):
    keys = _literals(r'async_abort\(\s*reason\s*=\s*"([a-z0-9_]+)"', FLOWS[flow])
    missing = sorted(keys - set(EN[flow].get("abort", {})))
    assert not missing, missing


@pytest.mark.parametrize("flow", sorted(FLOWS))
def test_every_shown_step_has_text(flow):
    keys = _literals(r'async_show_(?:form|menu)\(\s*step_id\s*=\s*"([a-z0-9_]+)"', FLOWS[flow])
    missing = sorted(keys - set(EN[flow]["step"]))
    assert not missing, missing


def test_every_options_menu_item_has_label():
    text = FLOWS["options"]
    items = _literals(r'menu_options\.append\("(\w+)"\)', text)
    for block in re.findall(r"menu_options\.extend\(\s*\[(.*?)\]", text, re.S):
        items |= _literals(r'"(\w+)"', block)
    steps = EN["options"]["step"]
    labelled = set(steps["init"]["menu_options"]) | set(steps["advanced"]["menu_options"])
    assert items and not sorted(items - labelled), sorted(items - labelled)


def test_strings_json_matches_english_translation():
    assert json.loads((ROOT / "strings.json").read_text()) == EN
