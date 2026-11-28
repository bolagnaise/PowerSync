"""The Tesla control method help text must describe every dropdown option."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


def _ev_provider_labels() -> list[str]:
    tree = ast.parse((ROOT / "const.py").read_text())
    names: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names[target.id] = node.value.value
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "EV_PROVIDERS" for t in node.targets)
        ):
            assert isinstance(node.value, ast.Dict)
            return [ast.literal_eval(v) for v in node.value.values]
    raise AssertionError("EV_PROVIDERS not found")


def _ev_provider_descriptions(data: object) -> list[str]:
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "data_description" and isinstance(value, dict) and "ev_provider" in value:
                found.append(value["ev_provider"])
            else:
                found.extend(_ev_provider_descriptions(value))
    return found


@pytest.mark.parametrize("filename", ["strings.json", "translations/en.json"])
def test_ev_provider_help_names_every_option(filename):
    descriptions = _ev_provider_descriptions(json.loads((ROOT / filename).read_text()))
    assert descriptions, filename
    labels = _ev_provider_labels()
    assert "Teslemetry Bluetooth" in labels
    for description in descriptions:
        for label in labels:
            short = label.split(" (")[0] if label.startswith("Both") else label
            assert short in description, (filename, label)
