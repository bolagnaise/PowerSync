from __future__ import annotations

import asyncio
import importlib
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _load_controller_module():
    saved = {
        name: sys.modules.get(name)
        for name in (
            "homeassistant",
            "homeassistant.core",
            "power_sync",
            "power_sync.const",
            "power_sync.optimization",
            "power_sync.optimization.battery_controller",
        )
    }

    ha_root = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_core.HomeAssistant = type("HomeAssistant", (), {})

    ps_module = types.ModuleType("power_sync")
    ps_module.__path__ = [str(COMPONENT_ROOT)]
    opt_module = types.ModuleType("power_sync.optimization")
    opt_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    const_module = types.ModuleType("power_sync.const")
    const_module.DOMAIN = "power_sync"
    const_module.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30

    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.core"] = ha_core
    sys.modules["power_sync"] = ps_module
    sys.modules["power_sync.optimization"] = opt_module
    sys.modules["power_sync.const"] = const_module
    sys.modules.pop("power_sync.optimization.battery_controller", None)

    module = importlib.import_module("power_sync.optimization.battery_controller")

    def restore() -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    return module, restore


class _States:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, entity_id: str):
        value = self._values.get(entity_id)
        if value is None:
            return None
        return SimpleNamespace(state=value)


class _Services:
    def __init__(self, response=None) -> None:
        self.calls = []
        self.response = response
        self.return_response_requests = []

    async def async_call(
        self,
        domain,
        service,
        data,
        blocking=False,
        return_response=False,
    ):
        self.calls.append((domain, service, data, blocking))
        self.return_response_requests.append(return_response)
        return self.response


class _FailingServices(_Services):
    async def async_call(
        self,
        domain,
        service,
        data,
        blocking=False,
        return_response=False,
    ):
        self.calls.append((domain, service, data, blocking))
        self.return_response_requests.append(return_response)
        raise RuntimeError("SolarEdge command was not confirmed")


def test_tesla_force_charge_uses_native_service_response():
    module, restore = _load_controller_module()
    try:
        services = _Services({"success": True, "error": None})
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.force_charge(30, 5000)) is True
        assert services.return_response_requests == [True]
    finally:
        restore()


def test_tesla_force_charge_rejects_failed_or_missing_service_response():
    module, restore = _load_controller_module()
    try:
        for response in ({"success": False, "error": "readback failed"}, None):
            services = _Services(response)
            hass = SimpleNamespace(services=services)
            controller = module.BatteryControllerWrapper(hass, "tesla")

            assert asyncio.run(controller.force_charge(30, 5000)) is False
            assert services.return_response_requests == [True]
    finally:
        restore()


def test_non_tesla_force_charge_keeps_fire_and_wait_service_contract():
    module, restore = _load_controller_module()
    try:
        services = _Services()
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "sungrow")

        assert asyncio.run(controller.force_charge(30, 5000)) is True
        assert services.return_response_requests == [False]
    finally:
        restore()


def test_solaredge_optimizer_service_failure_returns_false():
    module, restore = _load_controller_module()
    try:
        services = _FailingServices()
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "solaredge")

        assert asyncio.run(controller.force_charge(30, 5000)) is False
        assert services.calls == [
            (
                "power_sync",
                "force_charge",
                {"duration": 30, "power_w": 5000, "source": "optimizer"},
                True,
            )
        ]
        assert services.return_response_requests == [False]
    finally:
        restore()


def test_tesla_force_discharge_uses_native_service_response():
    module, restore = _load_controller_module()
    try:
        services = _Services({"success": True, "error": None})
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.force_discharge(30, 5000)) is True
        assert services.return_response_requests == [True]
    finally:
        restore()


def test_tesla_force_discharge_rejects_failed_or_missing_service_response():
    module, restore = _load_controller_module()
    try:
        for response in ({"success": False, "error": "tariff upload failed"}, None):
            services = _Services(response)
            hass = SimpleNamespace(services=services)
            controller = module.BatteryControllerWrapper(hass, "tesla")

            assert asyncio.run(controller.force_discharge(30, 5000)) is False
            assert services.return_response_requests == [True]
    finally:
        restore()


def test_non_tesla_force_discharge_keeps_fire_and_wait_service_contract():
    module, restore = _load_controller_module()
    try:
        services = _Services()
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "sungrow")

        assert asyncio.run(controller.force_discharge(30, 5000)) is True
        assert services.return_response_requests == [False]
    finally:
        restore()


def test_tesla_forced_restore_requires_handler_confirmation():
    module, restore = _load_controller_module()
    try:
        for response, expected in (
            ({"success": True, "error": None}, True),
            ({"success": False, "error": "readback failed"}, False),
            (None, False),
        ):
            services = _Services(response)
            controller = module.BatteryControllerWrapper(
                SimpleNamespace(services=services),
                "tesla",
            )

            assert asyncio.run(controller.restore_normal(force_restore=True)) is expected
            assert services.return_response_requests == [True]
            assert services.calls[0][2] == {
                "source": "optimizer",
                "_allow_monitoring_restore": True,
                "_force_restore": True,
                "_confirm_restore": True,
            }
    finally:
        restore()


def test_native_restore_settling_keeps_false_result_without_error_traceback(caplog):
    import logging
    module, restore = _load_controller_module()
    try:
        outcomes = ['pending', 'failure', 'success']
        async def async_call(*args, **kwargs):
            outcome = outcomes.pop(0)
            if outcome == 'pending':
                raise module.NativeMaxRestorePending('settings restored; physical settling pending')
            if outcome == 'failure':
                raise RuntimeError('restore readback failed')
        controller = module.BatteryControllerWrapper(
            SimpleNamespace(services=SimpleNamespace(async_call=async_call)), 'tesla')
        caplog.set_level(logging.INFO, logger=module.__name__)
        assert asyncio.run(controller.restore_normal()) is False
        assert controller.restore_pending is True
        assert 'awaiting physical settling' in caplog.text
        assert not any(r.levelno >= logging.WARNING or r.exc_info for r in caplog.records)
        caplog.clear()
        assert asyncio.run(controller.restore_normal()) is False
        assert controller.restore_pending is False
        assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)
        assert asyncio.run(controller.restore_normal()) is True
        assert controller.restore_pending is False
    finally:
        restore()


def test_force_charge_waiting_for_settling_is_not_logged_as_a_failure(caplog):
    """Ticket 480: the 04:55 wait was logged twice as an error with a traceback."""
    import logging
    module, restore = _load_controller_module()
    try:
        async def async_call(*args, **kwargs):
            raise module.NativeMaxRestorePending('physical settling is pending')
        controller = module.BatteryControllerWrapper(
            SimpleNamespace(services=SimpleNamespace(async_call=async_call)), 'tesla')
        caplog.set_level(logging.INFO, logger=module.__name__)
        assert asyncio.run(controller.force_charge(30, 0)) is False
        assert 'charge waits for the previous session to settle' in caplog.text
        assert not any(r.levelno >= logging.WARNING or r.exc_info for r in caplog.records)
    finally:
        restore()


def test_only_solax_routes_total_battery_discharge_to_service():
    module, restore = _load_controller_module()
    try:
        solax_services = _Services()
        solax = module.BatteryControllerWrapper(
            SimpleNamespace(services=solax_services),
            "solax",
        )
        assert asyncio.run(
            solax.force_discharge(
                30,
                1000,
                battery_discharge_w=3000,
            )
        ) is True
        assert solax_services.calls[0][2]["power_w"] == 1000
        assert solax_services.calls[0][2]["battery_discharge_w"] == 3000

        sungrow_services = _Services()
        sungrow = module.BatteryControllerWrapper(
            SimpleNamespace(services=sungrow_services),
            "sungrow",
        )
        assert asyncio.run(
            sungrow.force_discharge(
                30,
                1000,
                battery_discharge_w=3000,
            )
        ) is True
        assert sungrow_services.calls[0][2]["power_w"] == 1000
        assert "battery_discharge_w" not in sungrow_services.calls[0][2]
    finally:
        restore()


def test_tesla_mode_reads_current_ha_entity_but_backup_reserve_prefers_cache():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({
                "select.power_sync_tesla_operation_mode": "autonomous",
                "number.power_sync_tesla_backup_reserve": "0.0",
            }),
            data={
                "power_sync": {
                    "entry-1": {
                        "coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 20,
                            }
                        )
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.get_tesla_operation_mode()) == "autonomous"
        assert asyncio.run(controller.get_backup_reserve()) == 20
    finally:
        restore()


def test_tesla_backup_reserve_uses_cloud_site_info_cache_as_user_facing():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "entry": SimpleNamespace(data={"powerwall_local_paired": True}),
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 5,
                            }
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.get_backup_reserve()) == 5
    finally:
        restore()


def test_tesla_backup_reserve_ignores_unverified_local_conversion():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=10),
                                last_success_ts=time.time(),
                                last_success_monotonic=time.monotonic(),
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 18,
                            }
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.get_backup_reserve()) == 18
    finally:
        restore()


def test_tesla_backup_reserve_cloud_trust_survives_wall_clock_jump(monkeypatch):
    """Cloud provenance uses monotonic age even across an NTP step."""
    module, restore = _load_controller_module()
    try:
        real_wall = time.time()
        real_mono = time.monotonic()
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=10),
                                last_success_ts=real_wall,
                                last_success_monotonic=real_mono,
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 18,
                            },
                            _site_info_last_fetch=real_mono
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        # Simulate an NTP step: wall clock jumps far ahead of when the
        # snapshot was stamped, while the monotonic clock barely advances.
        monkeypatch.setattr(module.time, "time", lambda: real_wall + 10_000)

        reading = asyncio.run(controller.read_backup_reserve())
        assert reading.percent == 18
        assert reading.trust == module.ReserveTrust.CLOUD_FRESH
    finally:
        restore()


def test_tesla_backup_reserve_ignores_pending_target():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local_backup_reserve_write_user_pct": 10,
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=18),
                                last_success_ts=time.time(),
                                last_success_monotonic=time.monotonic(),
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 18,
                            }
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.get_backup_reserve()) == 18
    finally:
        restore()


def test_tesla_backup_reserve_ignores_stale_local_readback():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=10),
                                last_success_ts=time.time() - 120,
                                last_success_monotonic=time.monotonic() - 120,
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 18,
                            }
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.get_backup_reserve()) == 18
    finally:
        restore()


def test_optimizer_backup_reserve_write_marks_source():
    module, restore = _load_controller_module()
    try:
        services = _Services({"success": True, "error": None})
        hass = SimpleNamespace(services=services)
        controller = module.BatteryControllerWrapper(hass, "tesla")

        assert asyncio.run(controller.set_backup_reserve(52))
        assert services.return_response_requests == [True]

        assert services.calls == [
            (
                "power_sync",
                "set_backup_reserve",
                {"percent": 52, "source": "optimizer"},
                True,
            )
        ]
    finally:
        restore()


def test_optimizer_backup_reserve_rejects_failed_or_missing_service_response():
    module, restore = _load_controller_module()
    try:
        for response in ({"success": False, "error": "write failed"}, None):
            services = _Services(response)
            hass = SimpleNamespace(services=services)
            controller = module.BatteryControllerWrapper(hass, "tesla")

            assert asyncio.run(controller.set_backup_reserve(52)) is False
            assert services.return_response_requests == [True]
    finally:
        restore()


def test_backup_reserve_reads_coordinator_data_before_controller():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "sungrow_coordinator": SimpleNamespace(
                            data={"backup_reserve": 15},
                            _controller=SimpleNamespace(),
                        )
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "sungrow")

        assert asyncio.run(controller.get_backup_reserve()) == 15
    finally:
        restore()


def test_read_backup_reserve_pending_target_cannot_override_fresh_cloud():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local_backup_reserve_write_user_pct": 10,
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=18),
                                last_success_ts=time.time(),
                                last_success_monotonic=time.monotonic(),
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={"backup_reserve_percent": 18},
                            _site_info_last_fetch=time.monotonic(),
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 18
        assert reading.trust == module.ReserveTrust.CLOUD_FRESH
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_local_conversion_cannot_override_fresh_cloud():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "powerwall_local": {
                            "coordinator": SimpleNamespace(
                                data=SimpleNamespace(backup_reserve_percent=10),
                                last_success_ts=time.time(),
                                last_success_monotonic=time.monotonic(),
                            )
                        },
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={"backup_reserve_percent": 18},
                            _site_info_last_fetch=time.monotonic(),
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 18
        assert reading.trust == module.ReserveTrust.CLOUD_FRESH
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_cloud_cache_fresh_fetch_is_cloud_fresh():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={"backup_reserve_percent": 20},
                            _site_info_last_fetch=time.monotonic(),
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 20
        assert reading.trust == module.ReserveTrust.CLOUD_FRESH
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_cloud_cache_old_fetch_is_cloud_stale():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={"backup_reserve_percent": 20},
                            _site_info_last_fetch=time.monotonic()
                            - module.TESLA_SITE_INFO_MAX_AGE_SECONDS
                            - 1,
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 20
        assert reading.trust == module.ReserveTrust.CLOUD_STALE
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_missing_last_fetch_treated_as_cloud_stale():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "entry": SimpleNamespace(data={"powerwall_local_paired": True}),
                        "tesla_coordinator": SimpleNamespace(
                            _site_info_cache={
                                "default_real_mode": "self_consumption",
                                "backup_reserve_percent": 5,
                            }
                        ),
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 5
        assert reading.trust == module.ReserveTrust.CLOUD_STALE
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_no_cloud_cache_falls_back_to_entity():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({"number.power_sync_tesla_backup_reserve": "0.0"}),
            data={"power_sync": {"entry-1": {}}},
        )
        controller = module.BatteryControllerWrapper(hass, "tesla")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 0
        assert reading.trust == module.ReserveTrust.ENTITY
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_read_backup_reserve_non_tesla_coordinator_data_is_live():
    module, restore = _load_controller_module()
    try:
        hass = SimpleNamespace(
            states=_States({}),
            data={
                "power_sync": {
                    "entry-1": {
                        "sungrow_coordinator": SimpleNamespace(
                            data={"backup_reserve": 15},
                            _controller=SimpleNamespace(),
                        )
                    }
                }
            },
        )
        controller = module.BatteryControllerWrapper(hass, "sungrow")

        reading = asyncio.run(controller.read_backup_reserve())

        assert reading.percent == 15
        assert reading.trust == module.ReserveTrust.LIVE
        assert asyncio.run(controller.get_backup_reserve()) == reading.percent
    finally:
        restore()


def test_reserve_unknown_or_future_cloud_age_never_becomes_trusted(monkeypatch):
    module, restore = _load_controller_module()
    try:
        monkeypatch.setattr(module.time, 'monotonic', lambda: 100)
        coord = SimpleNamespace(_site_info_cache={'backup_reserve_percent': 50})
        hass = SimpleNamespace(states=_States({}), data={'power_sync': {'entry': {
            'tesla_coordinator': coord,
            'powerwall_local_backup_reserve_write_user_pct': 40,
            'powerwall_local': {'coordinator': SimpleNamespace(
                data=SimpleNamespace(backup_reserve_percent=40), last_success_monotonic=100)},
        }}})
        controller = module.BatteryControllerWrapper(hass, 'tesla')
        for timestamp in (None, 0, 101):
            coord._site_info_last_fetch = timestamp
            reading = asyncio.run(controller.read_backup_reserve())
            assert reading.percent == 50
            assert reading.trust == module.ReserveTrust.CLOUD_STALE
            assert reading.trust not in module.TRUSTED_FOR_PERSIST
        coord._site_info_cache = None
        reading = asyncio.run(controller.read_backup_reserve())
        assert reading.percent is None
        assert reading.trust == module.ReserveTrust.NONE
    finally:
        restore()
