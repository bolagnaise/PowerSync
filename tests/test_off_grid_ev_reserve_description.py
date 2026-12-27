"""The off-grid EV reserve protects the home; it is not energy held for the car."""

from pathlib import Path

import yaml

SERVICES = (
    Path(__file__).resolve().parents[1]
    / "custom_components" / "power_sync" / "services.yaml"
)


def test_off_grid_ev_reserve_is_described_as_a_home_protection_floor():
    service = yaml.safe_load(SERVICES.read_text())["set_off_grid_ev_reserve"]
    percent = service["fields"]["percent"]["description"]
    assert "kept for the home" in service["description"]
    assert "below which Tesla stops vehicle charging" in percent
    for text in (service["description"], percent):
        assert "for vehicle charging" not in text
        assert "for EV charging" not in text
