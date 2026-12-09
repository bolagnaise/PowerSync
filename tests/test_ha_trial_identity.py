"""One-trial-per-system identifiers reported with the licence refresh."""
import importlib.util
from pathlib import Path
import sys
import types

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_ha_trial_identity"
pkg = types.ModuleType(PACKAGE); pkg.__path__ = [str(ROOT / "custom_components/power_sync")]
lic = types.ModuleType(f"{PACKAGE}.licensing"); lic.__path__ = [str(ROOT / "custom_components/power_sync/licensing")]
sys.modules[PACKAGE] = pkg; sys.modules[f"{PACKAGE}.licensing"] = lic


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module; spec.loader.exec_module(module)
    return module


const = load("custom_components/power_sync/const.py", f"{PACKAGE}.const")
identity = load("custom_components/power_sync/licensing/trial_identity.py", f"{PACKAGE}.licensing.trial_identity")


def test_known_identifiers_per_system_and_nothing_else():
    entries = [
        {const.CONF_BATTERY_SYSTEM: "tesla", const.CONF_TESLA_ENERGY_SITE_ID: 1234567, "tesla_api_token": "secret"},
        {const.CONF_BATTERY_SYSTEM: "foxess", const.CONF_FOXESS_CLOUD_DEVICE_SN: " FOX123 "},
        {const.CONF_BATTERY_SYSTEM: "sigenergy", const.CONF_SIGENERGY_STATION_ID: "ST-1", const.CONF_ENPHASE_SERIAL: "ENV1"},
        {const.CONF_BATTERY_SYSTEM: "alphaess", const.CONF_ALPHAESS_CLOUD_SERIAL: "AL1"},
        {const.CONF_BATTERY_SYSTEM: "custom"},
        {const.CONF_BATTERY_SYSTEM: "foxess", const.CONF_FOXESS_CLOUD_DEVICE_SN: "fox123"},
    ]
    assert identity.trial_system_identities(entries) == [
        {"provider": "tesla", "id": "1234567"},
        {"provider": "foxess", "id": "FOX123"},
        {"provider": "sigenergy", "id": "ST-1"},
        {"provider": "enphase", "id": "ENV1"},
        {"provider": "alphaess", "id": "AL1"},
    ]


def test_local_powerwall_site_id_and_limits():
    assert identity.trial_system_identities([{const.CONF_POWERWALL_LOCAL_ENERGY_SITE_ID: "99"}]) == [{"provider": "tesla", "id": "99"}]
    assert identity.trial_system_identities([{const.CONF_BATTERY_SYSTEM: "tesla", const.CONF_TESLA_ENERGY_SITE_ID: "x" * 65}]) == []
    many = [{const.CONF_BATTERY_SYSTEM: "foxess", const.CONF_FOXESS_CLOUD_DEVICE_SN: f"S{i}"} for i in range(20)]
    assert len(identity.trial_system_identities(many)) == identity.MAX_SYSTEMS


def test_instance_id_is_hashed_and_stable():
    hashed_instance_id = identity.hashed_instance_id
    first = hashed_instance_id("0123456789abcdef0123456789abcdef")
    assert first == hashed_instance_id("0123456789abcdef0123456789abcdef")
    assert len(first) == 64 and "0123456789abcdef" not in first
    assert hashed_instance_id("") is None and hashed_instance_id(None) is None


def test_legacy_entry_without_brand_uses_present_identifier():
    assert identity.trial_system_identities([{const.CONF_SIGENERGY_STATION_ID: "102025092300219"}]) == [
        {"provider": "sigenergy", "id": "102025092300219"}]
    assert identity.trial_system_identities([{const.CONF_TESLA_ENERGY_SITE_ID: 1234567}]) == [
        {"provider": "tesla", "id": "1234567"}]
