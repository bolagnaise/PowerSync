"""Home Assistant wiring for negative-import PV production controls."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import asyncio

from homeassistant.helpers.storage import Store
from .demand_charge_config import configured_demand_window
from .solar_production import (
    ENABLED, ENTITIES, ALL_PV, EntityProductionTarget, ProductionStopManager,
    current_import_price, finite_number, _datetime,
)
from .solar_production_native import NATIVE_BRANDS, NativeProductionTarget

_LOGGER = logging.getLogger(__name__)
POWER_ENTITY = "solar_production_power_entity"
PRICE_ENTITY = "solar_production_import_price_entity"


class SolarProductionRuntime:
    def __init__(
        self, hass, entry, data, permitted, coordinators, same_hybrid, *,
        curtailment_configured=None, optimizer_permitted=None, owned_restore_permitted=None,
    ):
        self.hass, self.entry, self.data = hass, entry, data
        self.coordinators = coordinators
        self.same_hybrid = same_hybrid
        self.controllers = {}
        self._permission = permitted
        self._curtailment_configured = curtailment_configured or (lambda: False)
        self._optimizer_permission = optimizer_permitted or permitted
        self.manager = ProductionStopManager(
            Store(hass, 1, f"power_sync.solar_production.{entry.entry_id}"),
            self.target, permitted,
            data.setdefault("inverter_control_lock", asyncio.Lock()),
            stop_permitted=self.can_stop,
            optimizer_stop_permitted=self.can_stop_for_optimizer,
            owned_restore_permitted=owned_restore_permitted,
        )
        self.paused = False
        self.after_restore = None
        self._tick_running = False

    def option(self, key, default=None):
        return self.entry.options.get(key, self.entry.data.get(key, default))

    def price(self):
        # A configured retail-price entity extends this to every tariff provider.
        # It must carry explicit interval bounds; last_changed alone is not a
        # tariff validity period (a price can remain unchanged across slots).
        entity = self.option(PRICE_ENTITY)
        if entity:
            state = self.hass.states.get(entity)
            if state is None:
                return None
            attrs = state.attributes
            unit = str(attrs.get("unit_of_measurement", "")).lower()
            factor = 100 if unit in ("$/kwh", "eur/kwh", "gbp/kwh", "aud/kwh", "€/kwh", "£/kwh") else 1 if unit in ("c/kwh", "¢/kwh", "p/kwh") else None
            price = finite_number(state.state)
            if price is None or factor is None:
                return None
            from types import SimpleNamespace
            coordinator = SimpleNamespace(data={"current": [{
                "type": "CurrentInterval", "channelType": "general", "perKwh": price * factor,
                "startTime": attrs.get("startTime") or attrs.get("valid_from"),
                "endTime": attrs.get("endTime") or attrs.get("valid_to"),
            }]})
            return current_import_price((coordinator,), datetime.now(timezone.utc))
        provider = self.option("electricity_provider", "amber")
        # AEMO/KWatch are wholesale observations, not retail import tariffs.
        retail = {
            "amber": self.coordinators[0], "localvolts": self.coordinators[1],
            "octopus": self.coordinators[2], "epex": self.coordinators[3],
            # Tesla Electric publishes retail rows in the AEMO coordinator slot.
            "tesla_electric": self.data.get("aemo_sensor_coordinator"),
        }.get(provider)
        return current_import_price((retail,), datetime.now(timezone.utc))

    def request_current_price(self):
        """Fetch Amber's next interval now; other providers keep their own timing."""
        if self.option(PRICE_ENTITY) or self.option("electricity_provider", "amber") != "amber":
            return
        coordinator = self.coordinators[0]
        if coordinator is not None:
            self.hass.async_create_task(coordinator.async_request_refresh())

    def grid_connected(self):
        now = datetime.now(timezone.utc)
        entity = self.option("solar_production_grid_connected_entity")
        if entity:
            state = self.hass.states.get(entity)
            value = str(state.state).lower() if state else ""
            stamp = _datetime(getattr(state, "last_reported", None) or getattr(state, "last_updated", None))
            connected = value == "on" if str(entity).startswith("binary_sensor.") else value in ("active", "connected", "systemgridconnected", "on-grid")
        else:
            optimizer = self.data.get("optimization_coordinator")
            coordinator = (
                self.data.get("tesla_coordinator")
                or self.data.get("sigenergy_coordinator")
                or getattr(optimizer, "energy_coordinator", None)
            )
            if coordinator is None or not getattr(coordinator, "last_update_success", True):
                return False
            data = getattr(coordinator, "data", {}) or {}
            if data.get("telemetry_ready") is False:
                return False
            stamp = _datetime(data.get("last_update"))
            status = data.get("grid_status")
            if status is not None:
                connected = str(status).lower() in ("active", "systemgridconnected", "on-grid", "connected")
            else:
                # A valid utility-meter reading with non-zero flow also
                # proves a grid connection. A silent or inferred meter can't.
                grid_kw = finite_number(data.get("grid_power"))
                connected = (
                    not data.get("cloud_backend") and data.get("grid_power_valid") is True
                    and grid_kw is not None and abs(grid_kw) >= 0.05
                )
        return bool(connected and stamp and timedelta(0) <= now - stamp <= timedelta(seconds=90))

    def optimizer_targets(self):
        optimizer = self.data.get("optimization_coordinator")
        if not getattr(optimizer, "enabled", False) or not (
            self._curtailment_configured() or self.option(ENABLED, False)
        ):
            return []
        can_hold = getattr(optimizer, "supports_negative_import_hold", None)
        return self.identities(automatic=True) if callable(can_hold) and can_hold() else []

    def optimizer_may_control(self):
        if not self._optimizer_permission():
            return False
        optimizer = self.data.get("optimization_coordinator")
        active_force = getattr(optimizer, "_get_active_force_state", None)
        force = (active_force() or {}) if callable(active_force) else {}
        return not (force.get("active") and force.get("source") != "optimizer")

    def policy_enabled(self):
        if self.optimizer_targets():
            return self.optimizer_may_control()
        return self.option(ENABLED, False)

    def wants_import(self):
        price = self.price()
        return (
            not self.paused and self.policy_enabled() and price is not None
            and price < 0 and self._permission() and not self.demand_protected()
        )

    def demand_protected(self):
        demand = configured_demand_window(self.entry)
        if demand is None:
            return False
        from homeassistant.util import dt as dt_util

        # The normal control tick runs every 15 seconds. Start restoring
        # during the preceding minute so slow inverter writes have time.
        return demand.overlaps(dt_util.now(), 2)

    def can_project(self):
        return bool(
            self.policy_enabled() and self.option(ALL_PV, False)
            and self.manager.device_confirmed and not self.manager.suspended
            and self.manager.physical_converged is not False
            and self._permission() and not self.paused and self.grid_connected()
            and not self.demand_protected()
        )

    def can_stop(self):
        return self.wants_import() and self.grid_connected()

    def can_stop_for_optimizer(self):
        return not self.manager.suspended and bool(self.optimizer_targets()) and self.can_stop()

    def optimizer_stop_active(self):
        return (
            self.manager.optimizer_owns_control and self.manager.device_confirmed
            and not self.manager.suspended and self.can_stop_for_optimizer()
        )

    def can_project_grid_only(self):
        return self.optimizer_stop_active()

    def identities(self, *, automatic=False):
        entities = self.option(ENTITIES, [])
        if entities:
            if not isinstance(entities, list):
                return []
            if any(not isinstance(entity, str) or entity.split(".")[0] not in ("switch", "number") for entity in entities):
                return []
            return [{"entity_id": entity} for entity in dict.fromkeys(entities)]
        identities = []
        sigenergy = self.data.get("sigenergy_coordinator")
        if (
            self.option("battery_system") == "sigenergy" and sigenergy is not None
            and (not automatic or self.option(ENABLED, False) or self.option("sigenergy_dc_curtailment_enabled", False))
        ):
            identities.append({"brand": "sigenergy", "host": sigenergy.host,
                               "port": sigenergy.port, "slave_id": sigenergy.slave_id,
                               "model": "sigenstor"})
        brand = self.option("inverter_brand")
        separate_pv = not self.same_hybrid() and not (
            brand == "fronius" and self.option("battery_system") == "fronius_reserva"
        )
        if self.option("ac_inverter_curtailment_enabled", False) and brand in NATIVE_BRANDS and separate_pv:
            identity = {"brand": brand, "host": self.option("inverter_host", ""),
                        "port": self.option("inverter_port", 502), "slave_id": self.option("inverter_slave_id", 1),
                        "model": self.option("inverter_model")}
            followers = self.option("inverter_follower_unit_ids", "") if brand == "solaredge" else ""
            if followers:
                from .inverters.solaredge import format_follower_unit_ids

                try:
                    followers = format_follower_unit_ids(followers)
                except ValueError:
                    # Never stop only part of a configured leader/follower site.
                    return identities
                if followers:
                    # Only leader/follower sites carry this key, so existing
                    # single-inverter journals keep their identity.
                    identity["follower_unit_ids"] = followers
            identities.append(identity)
        return identities

    def target(self, identity):
        if "entity_id" in identity:
            return EntityProductionTarget(self.hass, identity["entity_id"])
        if identity.get("brand") not in NATIVE_BRANDS:
            return None
        key = tuple(sorted(identity.items()))
        if key not in self.controllers:
            from .inverters import get_inverter_controller
            self.controllers[key] = get_inverter_controller(
                **identity, token=self.option("inverter_token"),
                enphase_username=self.option("enphase_username"),
                enphase_password=self.option("enphase_password"),
                enphase_serial=self.option("enphase_serial"),
                enphase_is_installer=self.option("enphase_is_installer", False),
                hass=self.hass, entry_id=self.entry.entry_id,
            )
        controller = self.controllers[key]
        return NativeProductionTarget(controller, identity) if controller else None

    @property
    def blocks_export_control(self):
        # Loading the journal precedes legacy callbacks even after a restart.
        return (
            self.paused or not self.manager.loaded or self.manager.owns_control
            or (self.manager.status == "external_control" and not self.manager.suspended and self.wants_import())
        )

    async def tick(self):
        if self._tick_running or (self.paused and not self.manager.optimizer_owns_control):
            return
        self._tick_running = True
        try:
            if self.paused:
                # An aborted settings reload still owes the owned restore.
                await self.manager.shutdown()
                return
            if self.wants_import() and self.option("battery_system") == "tesla":
                from .powerwall_local.curtailment_fallback import get_fallback
                fallback = get_fallback(self.hass, self.entry)
                if fallback.active:
                    await fallback.release(trigger_reason="negative_import_price")
            sensor = self.option(POWER_ENTITY)
            state = self.hass.states.get(sensor) if sensor else None
            power = finite_number(state.state) if state else None
            if power is not None:
                unit = state.attributes.get("unit_of_measurement")
                power = power * 1000 if unit == "kW" else power if unit == "W" else None
            self.manager.observe_power(power, state.last_updated if state else None)
            was_owned = self.manager.owns_control
            auto_targets = self.optimizer_targets()
            demand_protected = self.demand_protected()
            await self.manager.update(
                self.price() if self.grid_connected() else None,
                auto_targets or self.identities(),
                enabled=not demand_protected and (
                    self.optimizer_may_control() if auto_targets else self.option(ENABLED, False)
                ),
                optimizer_owned=bool(auto_targets),
            )
            if demand_protected and not self.manager.owns_control and self.policy_enabled():
                self.manager.status = "demand_window"
            elif not demand_protected and self.manager.status == "demand_window":
                self.manager.status = "normal"
            if self.wants_import() and not self.grid_connected() and not self.manager.owns_control:
                self.manager.status = "grid_unavailable"
            if was_owned and not self.manager.owns_control and not self.manager.suspended and self.after_restore and self._permission() and self.grid_connected() and self.price() is not None and self.price() >= 0:
                await self.after_restore()
            sensor = self.option(POWER_ENTITY)
            state = self.hass.states.get(sensor) if sensor else None
            power = finite_number(state.state) if state else None
            if power is not None:
                unit = state.attributes.get("unit_of_measurement")
                power = power * 1000 if unit == "kW" else power if unit == "W" else None
            self.manager.observe_power(power, state.last_updated if state else None)
        except Exception:
            self.manager.status = "control_error"
            self.manager.device_confirmed = False
            self.manager.physical_converged = None
            _LOGGER.exception("Negative import solar control failed; restore journal retained")
        finally:
            self._tick_running = False
            self.publish()

    def publish(self):
        before = self.data.get("solar_production_stop", {})
        self.data["solar_production_stop"] = self.manager.as_dict()
        self.data["solar_production_stop"]["enabled"] = bool(self.policy_enabled())
        self.data["solar_production_stop"]["import_price_cents"] = self.price()
        self.data["solar_production_stop"]["grid_connected"] = self.grid_connected()
        self.data["solar_production_stop"]["controls_all_pv"] = bool(self.option(ALL_PV, False))
        self.data["solar_production_stop"]["optimizer_stop_active"] = self.optimizer_stop_active()
        self.data["solar_production_stop"]["native_ac_owned"] = any(
            record["identity"].get("brand") == self.option("inverter_brand")
            and record["identity"].get("brand") in NATIVE_BRANDS - {"sigenergy"}
            and record["identity"].get("host") == self.option("inverter_host")
            for record in self.manager.records
        )
        current = self.data["solar_production_stop"]
        keys = (
            "device_limit_confirmed", "physical_converged", "restore_required",
            "state", "grid_connected", "optimizer_stop_active",
        )
        if not self.paused and any(before.get(key) != current.get(key) for key in keys):
            coordinator = self.data.get("optimization_coordinator")
            replan = getattr(coordinator, "_schedule_settings_reoptimization", None)
            if callable(replan):
                replan()

    async def manual_handoff(self):
        if self.manager.loaded and not self.policy_enabled() and not self.manager.owns_control:
            return True
        ok = await self.manager.release(suspend=True)
        self.publish()
        return ok

    async def shutdown(self):
        self.paused = True
        try:
            await self.manager.shutdown()
        finally:
            self.publish()
            for controller in self.controllers.values():
                if controller:
                    await controller.disconnect()
        return not self.manager.owns_control
