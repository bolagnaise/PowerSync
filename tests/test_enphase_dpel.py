from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _load_enphase_controller_module():
    saved = {
        name: sys.modules.get(name)
        for name in (
            "power_sync",
            "power_sync.inverters",
            "power_sync.inverters.enphase",
        )
    }

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync

    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters
    sys.modules.pop("power_sync.inverters.enphase", None)

    module = importlib.import_module("power_sync.inverters.enphase")

    def restore() -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    return module, restore


def test_dpel_uses_structured_relay_config_when_base_missing_it():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        payloads = []

        async def get_installed_capacity_w() -> float:
            return 4587.0

        async def get_dpel_base_settings() -> dict:
            return {
                "enable": False,
                "export_limit": True,
                "limit_value_W": 999.0,
            }

        async def post(endpoint: str, payload: dict) -> tuple[bool, int]:
            payloads.append((endpoint, payload))
            return True, 200

        controller._get_installed_capacity_w = get_installed_capacity_w
        controller._get_dpel_base_settings = get_dpel_base_settings
        controller._post = post

        assert asyncio.run(controller._set_dpel(enabled=True, limit_watts=0)) == (True, True)

        assert len(payloads) == 1
        endpoint, payload = payloads[0]
        assert endpoint == controller.ENDPOINT_DPEL

        settings = payload["dynamic_pel_settings"]
        assert settings["enable"] is True
        assert settings["export_limit"] is True
        assert settings["limit_value_W"] == 0.0
        assert settings["enable_dynamic_limiting"] is True
        assert settings["installed_capacity"] == 4587.0
        assert settings["relay_config"] == {
            "default_pct_limit": 0.0,
            "limit_levels": [
                {"relays": f"{relay_state:04b}", "pct_limit": 0.0}
                for relay_state in range(16)
            ],
        }
    finally:
        restore_module()


def test_dpel_keeps_boolean_relay_config_fallbacks_after_structured_default():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        payloads = []

        async def get_installed_capacity_w() -> float:
            return 4587.0

        async def get_dpel_base_settings() -> None:
            return None

        async def post(endpoint: str, payload: dict) -> tuple[bool, int]:
            payloads.append(payload)
            relay_config = payload["dynamic_pel_settings"].get("relay_config")
            return relay_config is True, 200 if relay_config is True else 400

        controller._get_installed_capacity_w = get_installed_capacity_w
        controller._get_dpel_base_settings = get_dpel_base_settings
        controller._post = post

        assert asyncio.run(controller._set_dpel(enabled=True, limit_watts=0)) == (True, True)

        relay_configs = [
            payload["dynamic_pel_settings"].get("relay_config")
            for payload in payloads[:3]
        ]
        assert relay_configs == [
            {
                "default_pct_limit": 0.0,
                "limit_levels": [
                    {"relays": f"{relay_state:04b}", "pct_limit": 0.0}
                    for relay_state in range(16)
                ],
            },
            False,
            True,
        ]
    finally:
        restore_module()


def test_dpel_uses_load_following_percentage_relay_config():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        payloads = []

        async def get_installed_capacity_w() -> float:
            return 4587.0

        async def get_dpel_base_settings() -> None:
            return None

        async def post(endpoint: str, payload: dict) -> tuple[bool, int]:
            payloads.append(payload)
            return True, 200

        controller._get_installed_capacity_w = get_installed_capacity_w
        controller._get_dpel_base_settings = get_dpel_base_settings
        controller._post = post

        assert asyncio.run(
            controller._set_dpel(
                enabled=True,
                limit_watts=2000,
                use_production_limit=True,
            )
        ) == (True, True)

        settings = payloads[0]["dynamic_pel_settings"]
        expected_pct = 2000 / 4587.0 * 100.0
        assert settings["export_limit"] is False
        assert settings["limit_value_W"] == 2000.0
        assert settings["relay_config"] == {
            "default_pct_limit": expected_pct,
            "limit_levels": [
                {"relays": f"{relay_state:04b}", "pct_limit": expected_pct}
                for relay_state in range(16)
            ],
        }
    finally:
        restore_module()


def test_dpel_restore_uses_full_percentage_relay_config():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        payloads = []

        async def get_installed_capacity_w() -> float:
            return 4587.0

        async def get_dpel_base_settings() -> None:
            return None

        async def post(endpoint: str, payload: dict) -> tuple[bool, int]:
            payloads.append(payload)
            return True, 200

        controller._get_installed_capacity_w = get_installed_capacity_w
        controller._get_dpel_base_settings = get_dpel_base_settings
        controller._post = post

        assert asyncio.run(controller._set_dpel(enabled=False, limit_watts=0)) == (True, True)

        settings = payloads[0]["dynamic_pel_settings"]
        assert settings["relay_config"] == {
            "default_pct_limit": 100.0,
            "limit_levels": [
                {"relays": f"{relay_state:04b}", "pct_limit": 100.0}
                for relay_state in range(16)
            ],
        }
    finally:
        restore_module()


def test_installer_capacity_correction_replaces_stale_cached_derivation():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        controller._installed_capacity_w = 6567.0

        async def get_dpel_settings() -> dict:
            return {"dynamic_pel_settings": {"installed_capacity": 7678}}

        controller._get_dpel_settings = get_dpel_settings

        assert asyncio.run(controller._get_installed_capacity_w()) == 7678.0
        assert controller._installed_capacity_w == 7678.0
    finally:
        restore_module()


def test_unavailable_dpel_read_never_reuses_stale_capacity():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        controller._installed_capacity_w = 6567.0
        inverter_reads = []

        async def get_dpel_settings() -> None:
            return None

        async def get(endpoint: str):
            inverter_reads.append(endpoint)
            return [{"maxReportWatts": 6567}]

        controller._get_dpel_settings = get_dpel_settings
        controller._get = get

        assert asyncio.run(controller._get_installed_capacity_w()) is None
        assert inverter_reads == []
    finally:
        restore_module()


def test_unavailable_capacity_read_strips_stale_cached_dpel_capacity():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")
        controller._installed_capacity_w = 6567.0
        payloads = []

        async def get_dpel_settings() -> None:
            return None

        async def get_dpel_base_settings() -> dict:
            return {
                "enable": False,
                "installed_capacity": 6567.0,
                "installed_capacity_W": 6567.0,
                "installedCapacity": 6567.0,
            }

        async def post(endpoint: str, payload: dict) -> tuple[bool, int]:
            payloads.append(payload)
            return True, 200

        controller._get_dpel_settings = get_dpel_settings
        controller._get_dpel_base_settings = get_dpel_base_settings
        controller._post = post

        assert asyncio.run(
            controller._set_dpel(
                enabled=True,
                limit_watts=2000,
                use_production_limit=True,
            )
        ) == (True, True)

        settings = payloads[0]["dynamic_pel_settings"]
        assert "installed_capacity" not in settings
        assert "installed_capacity_W" not in settings
        assert "installedCapacity" not in settings
    finally:
        restore_module()


def test_missing_gateway_capacity_uses_microinverter_sum_fallback():
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")

        async def get_dpel_settings() -> dict:
            return {"dynamic_pel_settings": {"enable": False}}

        async def get(endpoint: str):
            assert endpoint == controller.ENDPOINT_INVERTERS
            return [
                {"maxReportWatts": 3800},
                {"maxReportWatts": 2767},
            ]

        controller._get_dpel_settings = get_dpel_settings
        controller._get = get

        assert asyncio.run(controller._get_installed_capacity_w()) == 6567.0
    finally:
        restore_module()


def test_production_counters_stay_on_the_inverter_measurement_boundary():
    """#20: an EIM daily counter must not overwrite inverter lifetime data."""
    module, restore_module = _load_enphase_controller_module()
    try:
        controller = module.EnphaseController("192.0.2.10")

        inverter = {
            "type": "inverters",
            "activeCount": 23,
            "wNow": 5706,
            "whToday": 9812,
            "whLifetime": 8809304,
        }
        eim = {
            "type": "eim",
            "wNow": 5722,
            "whToday": 37912912,
        }

        async def get_production() -> dict:
            return {
                "production": [
                    eim,
                    inverter,
                ]
            }

        async def get(_endpoint: str):
            return None

        async def get_dpel_settings():
            return None

        controller._get_production = get_production
        controller._get = get
        controller._get_dpel_settings = get_dpel_settings

        attrs = asyncio.run(controller._read_all_data())

        assert attrs["production_w"] == 5722
        assert attrs["daily_production_wh"] == 9812
        assert attrs["lifetime_production_wh"] == 8809304
        assert 0 <= attrs["daily_production_wh"] <= attrs["lifetime_production_wh"]
    finally:
        restore_module()


def _status_with_dpel(module, dpel_response, inverter_watts=(400.0,) * 20):
    controller = module.EnphaseController("192.0.2.10")

    async def connect() -> bool:
        return True

    async def get_production() -> dict:
        return {"production": [{"type": "inverters", "activeCount": 20, "wNow": 1200}]}

    async def get(endpoint: str):
        if endpoint == controller.ENDPOINT_INVERTERS:
            return [{"maxReportWatts": watts} for watts in inverter_watts]
        return None

    async def get_dpel_settings():
        return dpel_response

    controller.connect = connect
    controller._get_production = get_production
    controller._get = get
    controller._get_dpel_settings = get_dpel_settings
    return asyncio.run(controller.get_status())


def test_status_reports_gateway_dpel_production_limit_as_curtailed():
    """#205: a held load-following DPEL must be visible after a restart.

    The gateway wraps its settings in ``dynamic_pel_settings`` with
    ``enable``/``limit_value_W``. Reading ``enabled``/``limit`` made every
    DPEL read look unlimited, so the status entity said "running" and the
    positive-price/disable restore paths never released the held limit.
    """
    module, restore_module = _load_enphase_controller_module()
    try:
        state = _status_with_dpel(module, {
            "dynamic_pel_settings": {
                "enable": True,
                "export_limit": False,
                "limit_value_W": 1500.0,
                "slew_rate": 100.0,
                "enable_dynamic_limiting": True,
                "relay_config": module.EnphaseController._dpel_relay_config(18.75),
            }
        })

        assert state.is_curtailed is True
        assert state.status == module.InverterStatus.CURTAILED
        assert state.attributes["dpel_enabled"] is True
        assert state.attributes["dpel_limit_w"] == 1500.0
        assert state.attributes["dpel_limit_type"] == "production"
        assert state.attributes["running_state"] == "production_limited"
    finally:
        restore_module()


def test_status_reports_relay_only_production_limit_as_curtailed():
    module, restore_module = _load_enphase_controller_module()
    try:
        state = _status_with_dpel(module, {
            "dynamic_pel_settings": {
                "enable": True,
                "export_limit": False,
                "enable_dynamic_limiting": True,
                "slew_rate": 100.0,
                "relay_config": module.EnphaseController._dpel_relay_config(25.0),
            }
        })

        assert state.is_curtailed is True
        assert state.attributes["dpel_relay_pct_limit"] == 25.0
    finally:
        restore_module()


def test_status_does_not_treat_export_limits_as_powersync_curtailment():
    """Restore values and installer export limits must never trigger restores."""
    module, restore_module = _load_enphase_controller_module()
    try:
        for limit in (50000.0, 5000.0, 0.0):
            state = _status_with_dpel(module, {
                "dynamic_pel_settings": {
                    "enable": True,
                    "export_limit": True,
                    "limit_value_W": limit,
                    "slew_rate": 100.0,
                    "enable_dynamic_limiting": True,
                }
            })
            assert state.is_curtailed is False
            assert state.status == module.InverterStatus.ONLINE
            assert state.attributes["dpel_limit_w"] == limit
            assert state.attributes["dpel_limit_type"] == "export"

        # A production limit at or above the array size is not limiting,
        # and a disabled DPEL is never curtailment.
        for settings in (
            {"enable": True, "export_limit": False, "limit_value_W": 8000.0},
            {"enable": False, "export_limit": False, "limit_value_W": 0.0},
        ):
            state = _status_with_dpel(module, {"dynamic_pel_settings": settings})
            assert state.is_curtailed is False
    finally:
        restore_module()


def test_status_reads_relay_table_export_gateway_payload_as_not_curtailed():
    """#205: the reporter's real relay-table DPEL read was not a limit.

    Every relay level at 100% in export mode, without a watt limit, must be
    reported as an unlimited export setting rather than as curtailment.
    """
    module, restore_module = _load_enphase_controller_module()
    try:
        state = _status_with_dpel(module, {
            "date": "2026-05-20 05:30:13",
            "dynamic_pel_settings": {
                "enable": True,
                "export_limit": True,
                "slew_rate": 100.0,
                "installed_capacity": 13896.0,
                "enable_dynamic_limiting": True,
                "relay_config": module.EnphaseController._dpel_relay_config(100.0),
            },
            "filename": "site_settings",
        }, inverter_watts=(114.4,) * 58)

        assert state.is_curtailed is False
        assert state.attributes["dpel_enabled"] is True
        assert state.attributes["dpel_limit_type"] == "export"
        assert state.attributes["dpel_relay_pct_limit"] == 100.0
        assert "dpel_limit_w" not in state.attributes
    finally:
        restore_module()


def test_production_limit_ceiling_uses_gateway_installed_capacity():
    """A depressed maxReportWatts sum must not hide a production limit."""
    module, restore_module = _load_enphase_controller_module()
    try:
        state = _status_with_dpel(module, {
            "dynamic_pel_settings": {
                "enable": True,
                "export_limit": False,
                "limit_value_W": 8000.0,
                "installed_capacity": 13896.0,
                "enable_dynamic_limiting": True,
            }
        }, inverter_watts=(114.4,) * 58)

        assert state.is_curtailed is True
    finally:
        restore_module()


def _restore_harness(module, current_dpel, **controller_kwargs):
    controller = module.EnphaseController("192.0.2.10", **controller_kwargs)
    calls = []

    async def connect() -> bool:
        return True

    async def get_dpel_settings():
        return current_dpel

    async def set_dpel(enabled, limit_watts=0, use_production_limit=False):
        calls.append((enabled, limit_watts))
        return True, True

    async def no_sleep(_seconds):
        return None

    controller.connect = connect
    controller._get_dpel_settings = get_dpel_settings
    controller._set_dpel = set_dpel
    return controller, calls, no_sleep


def test_restore_leaves_owner_disabled_gateway_dpel_disabled(monkeypatch):
    """Ticket 205: the owner chose "Disable Existing Settings" on the Envoy.

    The positive-price restore check must not re-enable export limiting when
    PowerSync holds no Enphase limit.
    """
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module, {"dynamic_pel_settings": {"enable": False}}
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        assert asyncio.run(controller.restore()) is True
        assert calls == []
    finally:
        restore_module()


def test_restore_still_reenables_dpel_after_powersync_disabled_it(monkeypatch):
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module, {"dynamic_pel_settings": {"enable": False}}
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        async def set_dpel(enabled, limit_watts=0, use_production_limit=False):
            calls.append((enabled, limit_watts))
            # Gateway rejects the zero-export enable but accepts the disable
            # fallback, so PowerSync curtails via the zero-export base profile.
            return (not enabled), True

        controller._set_dpel = set_dpel
        assert asyncio.run(controller.curtail()) is True
        assert calls == [(True, 0), (False, 0)]

        calls.clear()

        async def set_dpel_ok(enabled, limit_watts=0, use_production_limit=False):
            calls.append((enabled, limit_watts))
            return True, True

        controller._set_dpel = set_dpel_ok
        assert asyncio.run(controller.restore()) is True
        assert calls == [(True, 50000)]
        assert controller._restore_requires_dpel_enable is False
    finally:
        restore_module()


def test_restore_keeps_enabled_gateway_dpel_restore_write(monkeypatch):
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module,
            {"dynamic_pel_settings": {"enable": True, "export_limit": False, "limit_value_W": 0.0}},
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        assert asyncio.run(controller.restore()) is True
        assert calls == [(True, 50000)]
    finally:
        restore_module()


def test_restore_with_zero_export_profile_keeps_reenabling_disabled_dpel(monkeypatch):
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module,
            {"dynamic_pel_settings": {"enable": False}},
            zero_export_profile="Zero Export",
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        assert asyncio.run(controller.restore()) is True
        assert calls == [(True, 50000)]
    finally:
        restore_module()



def test_fresh_controller_restore_reenables_powersync_disabled_dpel(monkeypatch):
    """After a restart the in-memory curtail record is gone. A disabled DPEL
    that still carries PowerSync's structured relay_config may be PowerSync's
    own zero-export disable fallback, so restore must still re-enable it."""
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module,
            {
                "dynamic_pel_settings": {
                    "enable": False,
                    "export_limit": True,
                    "limit_value_W": 0.0,
                    "installed_capacity": 13896.0,
                    "relay_config": module.EnphaseController._dpel_relay_config(100.0),
                }
            },
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        assert asyncio.run(controller.restore()) is True
        assert calls == [(True, 50000)]
    finally:
        restore_module()


def test_fresh_controller_restore_reenables_boolean_relay_disabled_dpel(monkeypatch):
    """Older firmware accepts relay_config=False; that readback may be
    PowerSync's own disable fallback, not the owner's Envoy setting."""
    module, restore_module = _load_enphase_controller_module()
    try:
        controller, calls, no_sleep = _restore_harness(
            module, {"dynamic_pel_settings": {"enable": False, "relay_config": False}}
        )
        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

        assert asyncio.run(controller.restore()) is True
        assert calls == [(True, 50000)]
    finally:
        restore_module()
