"""Provider boundary for deliberate native Max, with one restore baseline.

Optimiser charge setup temporarily enables a known grid-charge setting only
under current PowerSync permission, with durable ownership and restoration.
This actuator never raises site limits.
A stricter software export cap is applied natively before tariff control.
A software battery-input ceiling is not promised by native Max.
Every local write and tariff retry must use its immediately acquired fence.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
import math
import time

from .battery_dispatch import battery_watts, site_grid_limits_w, validate_dispatch_config
from .full_rate_charge import native_max_charge_eligibility
from .control_method import control_policy_result
from .native_max_charge import (NativeMaxChargeError, NativeMaxRestorePending, NativeMaxTariffNotSubmitted,
    NativeMaxTariffRejected, NativeMaxExportNotSubmitted, NativeMaxExportRejected)
from ..tesla_export_permissions import EXPORT_RULES, ExportRuleReading

_LOGGER = logging.getLogger(__name__)


def _signed_export_limit(value):
    """Preserve valid signed limits, including Tesla's explicit unset sentinel.

    Missing or malformed evidence must never become an unset-cap permission,
    a restoration target, or proof that an external controller edited a cap.
    """
    if type(value) not in (int, float) or not math.isfinite(value) or value > 0:
        raise ValueError("Native export limit is unavailable or invalid")
    return value


class NativeMaxChargeAdapter:
    """Translate a durable Max session into acknowledged provider settings.

    ``read_tariff`` returns a fresh raw tariff. ``upload`` must invoke its
    async ``before_write`` callback before EACH POST, then invoke the returned
    synchronous fence immediately at submission. It confirms tariff readback.
    ``restorable`` rejects temporary controller tariffs. ``policy`` returns a
    current ControlPolicyResult or an exact legacy boolean; ``config`` reads
    current settings. Neither grants authority from a saved snapshot.
    """

    def __init__(self, *, client, identity, current_identity, policy, config,
                 read_tariff, upload, restorable, forcing_tariff,
                 budget, entry_id, site, tariff_matches=None, monotonic=time.monotonic,
                 settle_interval=5, direction="charge", clock=time.time,
                 read_export_rule=None, write_export_rule=None,
                 reconcile_managed=None, reconcile_timeout=20,
                 normal_tariff_source=None, normal_tariff_allowed=None,
                 tariff_park_allowed=None, powersync_force_tariff=None,
                 full_charge_allowed=None):
        self.client, self.identity = client, identity
        self.current_identity, self.policy, self.config = current_identity, policy, config
        self.read_tariff, self.upload, self.restorable = read_tariff, upload, restorable
        self.forcing_tariff = deepcopy(forcing_tariff)
        self.budget, self.entry_id, self.site = budget, entry_id, site
        self.monotonic = monotonic
        self.tariff_matches = tariff_matches or (lambda expected, observed: expected == observed)
        self.normal_tariff_source = normal_tariff_source
        self.normal_tariff_allowed = normal_tariff_allowed
        # Callable: may an unconfirmable tariff-only cleanup be parked behind
        # Self-Powered so Local V1R control continues? None disables parking.
        self.tariff_park_allowed = tariff_park_allowed
        # Callable: is a readback one of this integration's own temporary
        # force tariffs (any session's)? Cleanup may replace those.
        self.powersync_force_tariff = powersync_force_tariff
        # Callable: may an optimizer charge stay on at 100% (free import)?
        self.full_charge_allowed = full_charge_allowed
        self.token = None
        self._grid_charge_ready = False
        self._snapshot = None
        self._observed_at = None
        self.settle_interval = settle_interval
        self.direction = direction
        self.startup_kick = False
        self.planning_request = False
        self.clock = clock
        self._export_limit_ready = False
        self.guard_denial_reason = None
        self.read_export_rule, self.write_export_rule = read_export_rule, write_export_rule
        self.reconcile_managed = reconcile_managed
        self.reconcile_timeout = reconcile_timeout
        self._export_observation = None
        self._export_refresh = 0
        self._export_published_refresh = 0
        self._cloud_export_owned = False
        self._export_cloud_checked = False
        self._export_conflict = False
        self._export_missing_at = None
        self._export_untracked_ready = False
        self.ev_coexistence = False
        self._ev_coexistence_verified = False
        self._coexistence_provenance_stale = False
        self._coexistence_config_age_s = None
        self.export_preparation_required = False

    def _can_prepare_untracked_export(self, config):
        """An omitted preference permits explicit setup, never inferred permission."""
        info = config.get("site_info") if isinstance(config, dict) else None
        return (isinstance(info, dict) and info.get("customer_preferred_export_rule") is None
                and self._export_missing_at is not None and not self._export_conflict
                and 0 <= self.monotonic() - self._export_missing_at <= 5
                and self.current_identity() == self.identity and self.client.local_access_enabled
                and callable(self.write_export_rule))

    @staticmethod
    def _local_export_rule(config):
        info = config.get("site_info") if isinstance(config, dict) else None
        rule = info.get("customer_preferred_export_rule") if isinstance(info, dict) else None
        return rule if rule in EXPORT_RULES else None

    def _export_rule(self, config):
        """Permission sidecar never changes raw config or native freshness."""
        info = config.get("site_info") if isinstance(config, dict) else None
        raw = info.get("customer_preferred_export_rule") if isinstance(info, dict) else None
        if raw is not None and raw not in EXPORT_RULES:
            return None
        local = self._local_export_rule(config)
        if local is not None and not self._cloud_export_owned:
            return local
        observed = self._export_observation
        if (observed is None or self.current_identity() != self.identity
                or not 0 <= self.monotonic() - observed[1] <= 5):
            return None
        if local is not None and local != observed[0]:
            return None
        return observed[0]

    async def _observe_export_rule(self, config, *, require_cloud=False):
        self._export_refresh += 1
        refresh = self._export_refresh

        def publish(*, cloud_checked=False, missing_at=None, observation=None, adverse=False):
            # A superseded result cannot grant permission. A completed adverse
            # result still invalidates older proof while the newer read waits.
            if (self._export_refresh != refresh
                    and (not adverse or refresh <= self._export_published_refresh)):
                return
            # Watchdog and writer guards share the adapter. Keep a still-fresh
            # completed proof until its replacement read actually settles.
            self._export_cloud_checked = cloud_checked
            self._export_missing_at = missing_at
            self._export_observation = observation
            self._export_published_refresh = refresh

        local = self._local_export_rule(config)
        if local is not None and not (require_cloud or self._cloud_export_owned):
            publish()
            return local
        info = config.get("site_info") if isinstance(config, dict) else None
        raw = info.get("customer_preferred_export_rule") if isinstance(info, dict) else None
        if (raw is not None and raw not in EXPORT_RULES) or not callable(self.read_export_rule):
            publish()
            return None
        started = self.monotonic()
        try:
            reading = await asyncio.wait_for(self.read_export_rule(), timeout=3)
        except Exception:
            publish(cloud_checked=True, adverse=True)
            return None
        if (self.current_identity() != self.identity
                or not self.client.local_access_enabled
                or not 0 <= self.monotonic() - started <= 5):
            publish(cloud_checked=True, adverse=True)
            return None
        rule = reading.value if isinstance(reading, ExportRuleReading) else reading
        if rule not in EXPORT_RULES:
            # Only a valid direct cloud response which actually omits the
            # preference can use acknowledgement-only preparation. Transport,
            # malformed and conflicting replies do not establish omission.
            if (isinstance(reading, ExportRuleReading) and reading.status in ("absent", "null")
                    and local is None and raw is None):
                publish(cloud_checked=True, missing_at=started)
            else:
                publish(cloud_checked=True, adverse=True)
            return None
        if self._export_refresh != refresh:
            if rule != "battery_ok" or (local is not None and local != rule):
                publish(cloud_checked=True, adverse=True)
                return None
            if refresh <= self._export_published_refresh:
                return None
            # The watchdog guard can start a newer read while a writer fence
            # still awaits this one (ticket #236). Until that newer read
            # settles, this completed valid read is the freshest proof; a
            # later adverse result still replaces it.
            if local is not None:
                self._export_conflict = local != rule
            if self._export_conflict:
                return None
            self._export_cloud_checked = True
            self._export_missing_at = None
            self._export_observation = (rule, started)
            self._export_published_refresh = refresh
            return rule
        if local is not None:
            self._export_conflict = local != rule
        if self._export_conflict:
            publish(cloud_checked=True)
            return None
        publish(cloud_checked=True, observation=(rule, started))
        return rule

    async def _write_cloud_export(self, rule, before_write, write_intent, *, restoring=False,
                                  require_readback=True):
        """Keep an uncertain cloud command owned until its effect is observed."""
        if not callable(self.write_export_rule):
            return False
        recorded = False
        async def submitted():
            nonlocal recorded
            await before_write()
            await write_intent("export", rule)
            recorded = True
            return await before_write()
        async def write():
            try:
                options = {} if require_readback else {"require_readback": False}
                confirmed = await self.write_export_rule(rule, submitted, restoring=restoring, **options)
                if confirmed is True:
                    # Persist a terminal receipt inside the drained provider
                    # task even when its caller was cancelled during submission.
                    await write_intent("export_confirmed")
                return confirmed
            except NativeMaxExportNotSubmitted:
                if recorded:
                    await write_intent("export_not_submitted")
                return False
            except NativeMaxExportRejected:
                if recorded:
                    await write_intent("export_rejected")
                return False
        confirmed = await self._mutate(write())
        return confirmed is True

    def _matches(self, expected, observed):
        # A same-priced foreign tariff is not this session's restore owner.
        return (isinstance(observed, dict) and expected.get("code") == observed.get("code")
                and self.tariff_matches(expected, observed))

    async def _mutate(self, command):
        # A cancelled HTTP await is not proof the remote command was unsent.
        # Keep the bounded provider task until it settles before restoration
        # can overtake it. Driver timeouts and one tariff attempt bound this;
        # retries/readback cannot submit another write without a new fence.
        task = asyncio.create_task(command)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    break
            try:
                task.result()
            except BaseException:
                pass
            raise

    def _owned_before(self, baseline, before_write):
        async def before_owned_write(native_config=None):
            observed = await self.read_tariff()
            if not any(self._matches(candidate, observed) for candidate in
                    (baseline["tariff"], baseline["forcing_tariff"])):
                raise NativeMaxChargeError("Native Max tariff ownership changed; cleanup retained")
            fence = (await before_write() if native_config is None else
                     await before_write(native_config))
            def checked():
                if self.current_identity() != self.identity:
                    raise NativeMaxChargeError("Native Max paired identity changed")
                fence()
                if not self._forcing_permitted(require_export_limit=True):
                    raise NativeMaxChargeError("Native Max forcing policy changed")
            checked()
            return checked
        return before_owned_write

    def _deny(self, reason, **values):
        """Record a failed check without logging gateway config or identities."""
        self.guard_denial_reason = reason
        # Never interpolate raw config, exception messages, ownership tokens or
        # unexpected strings supplied by a device into support logs.
        safe_values = {
            key: value if (type(value) is bool or
                           (type(value) in (int, float) and math.isfinite(value)))
            else None for key, value in values.items()
        }
        _LOGGER.warning("Native Powerwall %s admission denied: reason=%s diagnostics=%s",
                        self.direction, reason, safe_values)
        return False

    def authority(self):
        try:
            validate_dispatch_config(self.direction, dict(self.config()))
            if self.identity != self.current_identity():
                return self._deny("native_max_identity_changed")
            policy = control_policy_result(self.policy())
            if not policy.allowed:
                return self._deny(policy.reason, policy_allowed=False)
            if not self.client.local_access_enabled:
                return self._deny("native_max_local_access_disabled")
            return True
        except (ValueError, TypeError):
            return self._deny("native_max_dispatch_config_invalid")

    def _site_ev_coexistence(self, config, info, native_limit):
        """Grant coexistence from fresh site caps, or a fresh explicit no-cap site.

        A charging site whose gateway explicitly reports no import limit and
        which has no PowerSync import limit is the owner's to manage: neither
        PowerSync nor Tesla has a limit to protect, so native Max and managed
        EV charging may run together. Missing or stale evidence stays closed.
        """
        if not isinstance(info, dict):
            return False
        unconstrained = (native_limit is None and self.direction == "charge"
                         and info.get("max_site_meter_power_ac") is not None)
        if not unconstrained and type(native_limit) not in (int, float):
            return False
        if not unconstrained and (not math.isfinite(native_limit) or native_limit <= 0):
            return False
        # A current DCQ sample can carry an old signed config. Only the
        # config coordinator's provenance can authorize site-controller
        # coexistence; a missing stamp remains fail-closed.
        config_observed = getattr(self._snapshot, "config_observed_monotonic", None)
        if (type(config_observed) not in (int, float) or not math.isfinite(config_observed)
                or not 0 <= self.monotonic() - config_observed <= 5):
            # Only the evidence age failed. A recurring guard may take one
            # fresh full read before refusing (ticket #228).
            self._coexistence_provenance_stale = True
            self._coexistence_config_age_s = (
                self.monotonic() - config_observed
                if type(config_observed) in (int, float) and math.isfinite(config_observed)
                else None)
            return False
        key = ("optimization_max_grid_import_w" if self.direction == "charge"
               else "optimization_max_grid_export_w")
        software = config.get(key)
        # Import: only blank is unset; a saved 0 W means no grid import.
        if software is None or (software == 0 and self.direction != "charge"):
            return True
        return (not unconstrained and type(software) in (int, float) and math.isfinite(software)
                and software > 0 and native_limit <= software)

    def _forcing_permitted(self, native_config=None, *, require_export_limit=False,
                           preparing=False):
        snapshot = self._snapshot
        if snapshot is None or self._observed_at is None:
            return self._deny("native_snapshot_unavailable")
        if not self.authority():
            return False
        maximum = self.budget.native_max_claim(self.site)
        if maximum and maximum.get("token") != self.token:
            return self._deny("native_max_site_already_owned")
        if (maximum and maximum.get("direction", "charge") != self.direction):
            return self._deny("native_max_direction_changed")
        self.ev_coexistence = False
        self._ev_coexistence_verified = False
        self._coexistence_provenance_stale = False
        self._coexistence_config_age_s = None
        self.export_preparation_required = False
        try:
            config = dict(self.config())
            if self.planning_request:
                capacity = config.get("powerwall_native_capacity_w")
                if type(capacity) not in (int, float) or not math.isfinite(capacity) or capacity <= 0:
                    return self._deny("native_capacity_unavailable", native_capacity_w=capacity)
            raw = snapshot.raw.get("config") if native_config is None else native_config
            info = raw.get("site_info") if isinstance(raw, dict) else None
            try:
                imported, _ = site_grid_limits_w(type("NativeBounds", (), {"raw": {"config": raw}})())
            except (ValueError, TypeError, KeyError):
                limits = info if isinstance(info, dict) else {}
                return self._deny("native_site_limits_invalid", site_info_present=isinstance(info, dict),
                                  native_import_limit_kw=limits.get("max_site_meter_power_ac"),
                                  native_export_limit_kw=limits.get("min_site_meter_power_ac"))
            permission = self._grid_value(raw)
            _, native_exported = site_grid_limits_w(type("NativeBounds", (), {"raw": {"config": raw}})())
            for setting, native_value in (("native_site_import_cap_w", imported),
                                           ("native_site_export_cap_w", native_exported)):
                required = config.get(setting)
                if required is not None and (native_value is None or native_value > required):
                    return self._deny("native_site_limit_not_enforced")
            coexistence_limit = imported
            if self.direction == "discharge":
                try:
                    _, coexistence_limit = site_grid_limits_w(
                        type("NativeBounds", (), {"raw": {"config": raw}})())
                except (ValueError, TypeError, KeyError):
                    coexistence_limit = None
            self._ev_coexistence_verified = self._site_ev_coexistence(
                config, info, coexistence_limit)
            if self.direction == "discharge" and not self._ev_coexistence_verified:
                configured = config.get("optimization_max_grid_export_w")
                self.export_preparation_required = bool(
                    preparing and self._export_cap_can_be_tightened(
                        info, coexistence_limit, configured))
            if (any(r.get("site") == self.site for r in self.budget.managed.values())
                    and not self._ev_coexistence_verified
                    and not self.export_preparation_required):
                return self._deny(
                    "managed_ev_ownership_present",
                    config_evidence_stale=self._coexistence_provenance_stale,
                    config_age_s=self._coexistence_config_age_s)
            if self.direction == "discharge":
                if not isinstance(info, dict) or "min_site_meter_power_ac" not in info:
                    return self._deny("native_export_limit_missing")
                age = self.monotonic() - self._observed_at
                if not 0 <= age <= 5:
                    return self._deny("native_snapshot_stale", evidence_age_s=age)
                if not self.authority():
                    return False
                try:
                    _signed_export_limit(info["min_site_meter_power_ac"])
                except ValueError:
                    return self._deny("native_export_limit_invalid",
                                      native_export_limit_kw=info["min_site_meter_power_ac"])
                _, exported = site_grid_limits_w(type("NativeBounds", (), {"raw": {"config": raw}})())
                configured = config.get("optimization_max_grid_export_w")
                if configured is not None and (type(configured) not in (int, float)
                        or not math.isfinite(configured) or configured <= 0):
                    return self._deny("software_export_limit_invalid", software_export_limit_w=configured)
                if (configured is not None
                        # A known unset sentinel can be tightened at acquisition.
                        # Forcing still requires a verified finite software cap.
                        and (not preparing and (self._export_limit_ready or require_export_limit)
                            and (exported is None or exported > configured))):
                    return self._deny("native_export_limit_exceeds_software_limit",
                                      native_export_limit_w=exported, software_export_limit_w=configured)
                export = self._export_rule(raw)
                if ((export not in EXPORT_RULES and not self._can_prepare_untracked_export(raw))
                        or (self._export_untracked_ready and export in ("never", "pv_only"))):
                    return self._deny("native_export_rule_invalid",
                        local_export_field_present="customer_preferred_export_rule" in info,
                        cloud_read_attempted=self._export_cloud_checked)
                try:
                    battery_watts("discharge", 1, snapshot, config)
                except (ValueError, TypeError, KeyError) as error:
                    reason = {
                        "Battery is at its discharge reserve floor": "discharge_reserve_floor_reached",
                        "Local dispatch requires confirmed grid connection": "grid_connection_unconfirmed",
                        "Missing or invalid battery SOC": "battery_soc_unavailable",
                        "Non-finite battery SOC": "battery_soc_unavailable",
                        "Battery SOC is out of range": "battery_soc_invalid",
                        "Grid export limit blocks force discharge": "native_export_limit_blocks_discharge",
                    }.get(str(error), "discharge_inputs_invalid")
                    return self._deny(reason, soc_percent=snapshot.soc,
                                      gateway_reserve_percent=snapshot.backup_reserve_percent,
                                      software_reserve=config.get("optimization_backup_reserve", .2),
                                      hardware_reserve=config.get("hardware_backup_reserve", 0),
                                      load_w=snapshot.load_w, solar_w=snapshot.solar_w)
                self.ev_coexistence = self._ev_coexistence_verified
                return True
            if type(permission) is not bool:
                return self._deny("grid_charging_permission_unknown")
            eligibility = native_max_charge_eligibility(
                source="native_manual_max", requested_power_w=0, grid_import_target_w=None,
                planning_charge_max_w=config.get("optimization_max_charge_w", 5000),
                software_import_max_w=config.get("optimization_max_grid_import_w"),
                native_import_max_w=imported, native_import_known=isinstance(info, dict),
                pending_ev_w=self.budget.unobserved_w(self.site),
                native_ev_active=self.budget.site_armed(self.site),
                ev_coexistence=self._ev_coexistence_verified,
                grid_charging_allowed=(permission is False or (
                    permission is True and self.planning_request
                    and not self._grid_charge_ready
                    and config.get("optimization_allow_grid_charge") is True)),
                grid_connected=snapshot.grid_status == "SystemGridConnected",
                soc=snapshot.soc, soc_cap=config.get("optimization_grid_charge_soc_cap", 1)*100,
                hold_full_battery=(self.planning_request is True
                    and callable(self.full_charge_allowed)
                    and self.full_charge_allowed() is True),
                evidence_fresh=0 <= self.monotonic()-self._observed_at <= 5,
                control_permitted=(authority_current := self.authority()))
            # Keep the precise runtime denial from the final authority fence;
            # the pure eligibility helper only knows its boolean outcome.
            if not authority_current:
                return False
            if not eligibility.eligible:
                return self._deny(eligibility.reason, native_import_limit_w=imported,
                                  software_import_limit_w=config.get("optimization_max_grid_import_w"),
                                  soc_percent=snapshot.soc,
                                  soc_cap_fraction=config.get("optimization_grid_charge_soc_cap", 1),
                                  evidence_age_s=self.monotonic()-self._observed_at)
            if eligibility.eligible:
                self.ev_coexistence = self._ev_coexistence_verified
            return eligibility.eligible
        except (ValueError, TypeError, KeyError):
            return self._deny("native_limit_or_config_invalid")

    def _sample_started(self, snapshot, fallback):
        started = getattr(snapshot, "observed_monotonic", None)
        return (started if type(started) in (int, float) and math.isfinite(started)
                and fallback <= started <= self.monotonic() else fallback)

    @staticmethod
    def _export_cap_can_be_tightened(info, native_limit, configured):
        return (isinstance(info, dict) and type(native_limit) in (int, float)
                and math.isfinite(native_limit) and native_limit > 0
                and type(configured) in (int, float) and math.isfinite(configured)
                and configured > 0 and native_limit > configured)

    async def prepare_admission(self):
        """Offer retained EVs fresh proof once per explicit charge acquisition.

        Verified native limits can permit coexistence before old EV demand has
        settled. That permission must not skip the read-only reconciliation.
        Keep these provider reads out of recurring policy and writer guards;
        the callback retains its own owner, task and two-sample fences.
        """
        reconcile = self.reconcile_managed
        if self.direction != "charge" or not callable(reconcile) or not self.authority():
            return
        await self.budget.load()
        if not any(record.get("site") == self.site for record in self.budget.managed.values()):
            return
        try:
            await asyncio.wait_for(reconcile(self.site), timeout=self.reconcile_timeout)
        except Exception:
            _LOGGER.warning("Native Powerwall managed EV reconciliation unavailable")

    async def guard(self, *, native_config=None, preparing=False):
        self.guard_denial_reason = "native_max_control_not_permitted"
        if not self.authority():
            return False
        await self.budget.load()
        reconcile = getattr(self, "reconcile_managed", None)
        try:
            started = self.monotonic()
            if native_config is not None:
                if not isinstance(native_config, dict):
                    return self._deny("native_config_unavailable")
                # A supplied writer config has no trustworthy timestamp. Read
                # a complete fresh snapshot and require exact config equality;
                # never promote DCQ receipt time into config provenance.
                self._snapshot = await asyncio.wait_for(self.client.get_snapshot(), timeout=10)
                fresh_config = (self._snapshot.raw.get("config")
                                 if isinstance(self._snapshot.raw, dict) else None)
                if fresh_config != native_config:
                    return self._deny("native_config_changed")
                config_provenance = getattr(self._snapshot, "config_observed_monotonic", None)
                observed = self._sample_started(self._snapshot, started)
                if not 0 <= self.monotonic() - observed <= 5:
                    refresh = getattr(self.client, "get_control_snapshot", None)
                    if not callable(refresh):
                        return self._deny("native_snapshot_stale")
                    refreshed_started = self.monotonic()
                    refreshed = await asyncio.wait_for(refresh(native_config), timeout=10)
                    refreshed_config = (refreshed.raw.get("config")
                                        if isinstance(refreshed.raw, dict) else None)
                    if refreshed_config != native_config:
                        return self._deny("native_config_changed")
                    # Preserve the original signed-config provenance exactly;
                    # only DCQ observation time may advance on this retry.
                    refreshed.config_observed_monotonic = config_provenance
                    self._snapshot = refreshed
                    started = refreshed_started
            else:
                self._snapshot = await asyncio.wait_for(self.client.get_snapshot(), timeout=10)
            self._observed_at = self._sample_started(self._snapshot, started)
            if self.direction == "discharge":
                await self._observe_export_rule(self._snapshot.raw.get("config"))
            if native_config is None and not 0 <= self.monotonic() - self._observed_at <= 5:
                # Refresh DCQ once without repeating the signed config read.
                # This path cannot grant config coexistence because the
                # supplied config has no fresh provenance; writer fences use
                # the explicit native_config branch above instead.
                started = self.monotonic()
                raw = self._snapshot.raw.get("config") if isinstance(self._snapshot.raw, dict) else None
                refresh = getattr(self.client, "get_control_snapshot", None)
                sample = asyncio.wait_for(
                    refresh(raw) if isinstance(raw, dict) and callable(refresh)
                    else self.client.get_snapshot(), timeout=10)
                if self.direction == "discharge":
                    # A slow refresh can outlive the cloud permission proof
                    # taken before it (ticket #236). Re-read it alongside the
                    # refresh so both proofs share one window; adverse or
                    # failed reads still deny.
                    self._snapshot, _ = await asyncio.gather(
                        sample, self._observe_export_rule(raw), return_exceptions=True)
                    if isinstance(self._snapshot, BaseException):
                        raise self._snapshot
                else:
                    self._snapshot = await sample
                self._observed_at = self._sample_started(self._snapshot, started)
            self.guard_denial_reason = "native_max_policy_denied"
            permitted = self._forcing_permitted(preparing=preparing)
            if (not permitted and native_config is None and self.direction == "charge"
                    and self.guard_denial_reason == "managed_ev_ownership_present"
                    and self._coexistence_provenance_stale):
                # A slow gateway read, or the live-data-only refresh above,
                # leaves no fresh config provenance even though the site's
                # limits still allow coexistence. Ending an active charge for
                # that hands EV demand to the battery (ticket #228). Take one
                # fresh full read; evidence that stays stale still refuses.
                started = self.monotonic()
                self._snapshot = await asyncio.wait_for(self.client.get_snapshot(), timeout=10)
                self._observed_at = self._sample_started(self._snapshot, started)
                if not self.authority():
                    return False
                permitted = self._forcing_permitted(preparing=preparing)
            if (not permitted and self.direction == "charge" and callable(reconcile)
                    and self.guard_denial_reason == "managed_ev_ownership_present"
                    and any(record.get("site") == self.site
                            for record in self.budget.managed.values())):
                try:
                    await asyncio.wait_for(reconcile(self.site), timeout=self.reconcile_timeout)
                except Exception:
                    _LOGGER.warning("Native Powerwall managed EV reconciliation unavailable")
                if not self.authority():
                    return False
                permitted = self._forcing_permitted()
            if permitted:
                self.guard_denial_reason = None
            return permitted
        except (ValueError, TypeError, KeyError, asyncio.TimeoutError):
            return self._deny("native_limit_evidence_unavailable")

    async def capture(self):
        self._export_limit_ready = False
        self._cloud_export_owned = False
        self._export_untracked_ready = False
        if not self.authority():
            raise NativeMaxChargeError("Native Max ownership is unavailable")
        started = self.monotonic()
        snapshot, tariff = await asyncio.gather(self.client.get_snapshot(), self.read_tariff())
        observed = self._sample_started(snapshot, started)
        config = snapshot.raw.get("config")
        if self.direction == "discharge":
            await self._observe_export_rule(config)
        refresh = getattr(self.client, "get_control_snapshot", None)
        if self.monotonic() - observed > 5 and isinstance(config, dict) and callable(refresh):
            observed = self.monotonic()
            snapshot = await asyncio.wait_for(refresh(config), timeout=10)
            observed = self._sample_started(snapshot, observed)
        info = config.get("site_info") if isinstance(config, dict) else None
        mode = config.get("default_real_mode") if isinstance(config, dict) else None
        reserve = info.get("backup_reserve_percent") if isinstance(info, dict) else None
        if (mode not in ("self_consumption", "autonomous", "backup")
                or type(reserve) not in (int, float) or not math.isfinite(reserve)
                or not 0 <= reserve <= 100 or not self.restorable(tariff)
                or not self._physical_sample(snapshot) or not 0 <= self.monotonic() - observed <= 5):
            raise NativeMaxChargeError("Exact native Max restoration baseline is unavailable")
        baseline = {"mode": mode, "reserve": reserve, "tariff": deepcopy(tariff),
                    "forcing_tariff": deepcopy(self.forcing_tariff),
                    "settle_charge_w": max(0, -snapshot.battery_w), "direction": self.direction}
        if (self.direction == "charge" and self.planning_request
                and info.get("disallow_charge_from_grid_with_solar_installed") is True):
            baseline["grid_charge_blocked"] = True
        if self.direction == "discharge":
            export = self._export_rule(config)
            untracked = export is None and self._can_prepare_untracked_export(config)
            if export not in EXPORT_RULES and not untracked:
                raise NativeMaxChargeError("Native discharge export baseline is unavailable")
            source = "untracked" if untracked else "local" if self._local_export_rule(config) is not None else "cloud"
            self._cloud_export_owned = source == "cloud"
            baseline["export_rule_source"] = source
            if untracked:
                baseline["export_permission_untracked"] = True
            else:
                baseline["export_rule"] = export
            _LOGGER.info("Native discharge original export permission source=%s rule=%s", source, export)
            config = dict(self.config())
            def percent(value):
                value = float(value)
                return value * 100 if value <= 1 else value
            try:
                original_limit = _signed_export_limit(info.get("min_site_meter_power_ac"))
            except ValueError as err:
                raise NativeMaxChargeError("Native discharge export limit baseline is unavailable") from err
            configured_limit = config.get("optimization_max_grid_export_w")
            force_limit = original_limit if configured_limit is None else max(original_limit, -configured_limit / 1000)
            baseline.update(export_limit=original_limit, force_export_limit=force_limit,
                settle_discharge_w=max(0, snapshot.battery_w),
                force_reserve=max(reserve, percent(config.get("optimization_backup_reserve", .2)),
                                  percent(config.get("hardware_backup_reserve", 0))))
        return baseline

    @staticmethod
    def _physical_sample(snapshot):
        values = [getattr(snapshot, key, None) for key in ("battery_w", "grid_w", "load_w", "solar_w")]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            return False
        battery, grid, load, solar = values
        # Signed PV meters can report small negative standby draw (the live
        # owner's gateway reports -3 W). Balance uses the signed value intact.
        return (snapshot.grid_status == "SystemGridConnected" and load >= 0
                and abs(grid + battery + solar - load) <= max(250, .05 * max(abs(grid), abs(battery), load)))

    async def settled(self, baseline):
        """Require two fresh, balanced physical samples before freeing EV capacity.

        Native TOU charging can persist after settings readback. Recovery starts
        these observations again; a previous process's sample is not reused.
        Solar surplus charging may continue normally after grid charging stops.
        """
        discharge = baseline.get("direction", "charge") == "discharge"
        original = baseline.get("settle_discharge_w" if discharge else "settle_charge_w", 0)
        if type(original) not in (int, float) or not math.isfinite(original) or original < 0:
            return False
        for index in range(2):
            if index:
                await asyncio.sleep(self.settle_interval)
            if self.current_identity() != self.identity:
                return False
            started = self.monotonic()
            snapshot = await self.client.get_snapshot()
            observed = self._sample_started(snapshot, started)
            raw = snapshot.raw.get("config")
            refresh = getattr(self.client, "get_control_snapshot", None)
            if self.monotonic() - observed > 5 and isinstance(raw, dict) and callable(refresh):
                observed = self.monotonic()
                snapshot = await asyncio.wait_for(refresh(raw), timeout=10)
                observed = self._sample_started(snapshot, observed)
            if (not 0 <= self.monotonic() - observed <= 5
                    or not self._physical_sample(snapshot)
                    or (snapshot.battery_w > max(original, snapshot.load_w - snapshot.solar_w) + 250
                        if discharge else -snapshot.battery_w > max(original, snapshot.solar_w - snapshot.load_w) + 250)):
                return False
        return True

    async def claim(self, token, deadline, *, preparing=False):
        self.token = token
        return await self.budget.claim_native_max(
            self.entry_id, self.site, token, deadline, direction=self.direction,
            ev_coexistence=self.ev_coexistence, preparing=preparing)

    async def release(self, token):
        if await self.restoration_tariff_current() is not True:
            return False
        result = await self.budget.release_native_max(self.entry_id, self.site, token)
        if result:
            self._export_limit_ready = False
            self._grid_charge_ready = False
            self._export_untracked_ready = False
            if self.token == token:
                self.token = None
        return result

    def pairing_recovery_current(self):
        return self.current_identity() == self.identity and self.client.local_access_enabled

    def _pairing_recovery_claim(self, record):
        return {"entry_id": self.entry_id, "token": record["id"],
                "expires_at": record["expires_at"], "direction": "charge",
                "preparing": False}

    async def pairing_recovery_site(self, record):
        """Prove the old owner is this site without trusting the changed key.

        Legacy native journals contain an opaque pairing hash. Their separate
        durable site claim is the provenance; a new pairing alone is not proof.
        This path only retires already released, expired charge settings. It
        never grants permission to restore through the replacement pairing.
        """
        baseline, progress = record["baseline"], record.get("cleanup", {})
        if (record["phase"] not in ("restoring", "settling", "restored")
                or baseline.get("direction", "charge") != "charge"
                or progress.get("mode_released") is not True
                or progress.get("reserve_released") is not True
                or self.clock() < record["expires_at"]
                or record.get("local_acceptance_until", 0) + 1 > self.clock()
                or record.get("kick_lease_until", 0) > self.clock()
                or any(record.get(key) for key in ("kick_pending", "grid_charge_intent",
                                                  "tariff_intent", "export_intent", "export_conflict"))
                or not self.pairing_recovery_current()):
            return None
        receipt = record.get("pairing_recovery")
        expected = {"site": self.site, "identity": self.identity, "token": record["id"]}
        if receipt is not None and any(receipt.get(key) != value for key, value in expected.items()):
            return None
        await self.budget.load()
        async with self.budget.lock:
            if not self.pairing_recovery_current():
                return None
            owner = self.budget.entries.get(f"native_max:{self.entry_id}")
            if owner is None:
                # Only confirmed persisted recovery can follow a site release
                # whose subsequent journal clear failed or was interrupted.
                return self.site if (not self.budget.native_max_claim(self.site)
                                     and record["phase"] == "restored" and receipt
                                     and receipt.get("confirmed") is True) else None
            claim = owner.get("native_max", {})
            defaults = {"direction": "charge", "ev_coexistence": False, "preparing": False}
            if (owner.get("site") != self.site or any(
                    claim.get(key, defaults.get(key)) != value
                    for key, value in self._pairing_recovery_claim(record).items())):
                return None
            return self.site

    async def release_after_pairing_change(self, record, fence):
        fence()
        # Journal persistence can yield for an arbitrary time. Repeat the
        # complete read-only proof after that save, before releasing capacity.
        if await self.pairing_recovery_complete(record, fence) is not True:
            return False
        fence()
        confirmed_at = self.monotonic()
        def release_fence():
            fence()
            if not 0 <= self.monotonic() - confirmed_at <= 5:
                raise NativeMaxRestorePending("Native Max pairing recovery proof expired")
        return await self.budget.release_native_max(
            self.entry_id, self.site, record["id"], expected=self._pairing_recovery_claim(record),
            before_release=release_fence)

    async def pairing_recovery_complete(self, record, fence):
        """Read-only confirmation; incomplete proof retains both journals."""
        # The cleanup watchdog can retry immediately after a failed attempt.
        # Cache only refusal, never successful readback or write authority.
        if self.monotonic() < getattr(self, "_pairing_recovery_retry_at", 0):
            return False
        async def current():
            fence()
            site = await self.pairing_recovery_site(record)
            fence()
            return site == self.site

        async def settings_released():
            if not await current():
                return False
            started = self.monotonic()
            config = await self.client._transport.read_config(self.client._din)
            fence()
            if (not await current() or not 0 <= self.monotonic() - started <= 5
                    or not isinstance(config, dict)):
                return False
            baseline = record["baseline"]
            info = config.get("site_info")
            mode = config.get("default_real_mode")
            reserve = info.get("backup_reserve_percent") if isinstance(info, dict) else None
            if (mode not in ("autonomous", "self_consumption", "backup")
                    or (mode == "autonomous" and baseline.get("mode") != "autonomous")
                    or type(reserve) not in (int, float) or not math.isfinite(reserve)
                    or not 0 <= reserve <= 100
                    or (reserve == baseline.get("force_reserve", 100) and reserve != baseline.get("reserve"))):
                return False
            started = self.monotonic()
            tariff = await self.read_tariff()
            fence()
            return (await current() and 0 <= self.monotonic() - started <= 5
                    and isinstance(tariff, dict) and bool(tariff)
                    and bool(self.restorable(tariff)))

        confirmed = False
        try:
            if not await settings_released():
                return False
            if await self.settled(deepcopy(record["baseline"])) is not True:
                return False
            # Re-read after the two physical samples; a new tariff or setting
            # must not be hidden by an earlier successful observation.
            confirmed = await settings_released()
            return confirmed
        except Exception:
            return False
        finally:
            if not confirmed:
                self._pairing_recovery_retry_at = self.monotonic() + 30

    async def restoration_tariff_current(self):
        """Revalidate saved cleanup progress without submitting any writes."""
        if self.current_identity() != self.identity:
            return None
        try:
            tariff = await self.read_tariff()
        except Exception:
            return None
        if (self.current_identity() != self.identity
                or not isinstance(tariff, dict) or not tariff):
            return None
        return bool(self.restorable(tariff))

    async def read_operation_mode(self):
        """Fresh gateway operation mode, or None when unreadable."""
        if self.current_identity() != self.identity:
            return None
        try:
            config = await self.client._transport.read_config(self.client._din)
        except Exception as err:
            _LOGGER.debug("Native Max operation mode read failed (%s)", type(err).__name__)
            return None
        mode = config.get("default_real_mode") if isinstance(config, dict) else None
        return mode if mode in ("autonomous", "self_consumption", "backup") else None

    async def write_operation_mode(self, target, expected, fence, *, write_intent):
        """Locally switch the operation mode only while it still reads ``expected``.

        Used to park and unpark a tariff cleanup that Tesla will not confirm.
        Every other config field is preserved by the transport's merge.
        """
        if target not in ("autonomous", "self_consumption") or expected not in ("autonomous", "self_consumption"):
            raise NativeMaxChargeError("Native Max operation mode change is invalid")
        def checked():
            if self.current_identity() != self.identity or not self.client.local_access_enabled:
                raise NativeMaxChargeError("Native Max paired cleanup identity changed")
            fence()
        checked()
        def owned(config):
            return isinstance(config, dict) and config.get("default_real_mode") == expected
        try:
            written = await self._mutate(self.client._transport.write_config(self.client._din,
                {"default_real_mode": target}, before_write=checked, validate_config=owned,
                before_submit=lambda until: write_intent("local", until)))
        except BaseException:
            await write_intent("wait_local")
            raise
        if written and await self.read_operation_mode() == target:
            await write_intent("local_confirmed")
            return True
        await write_intent("wait_local")
        return False

    def _grid_value(self, config):
        reader = getattr(self.client, "native_grid_charging_reading", None)
        if callable(reader):
            value = reader(config).disallowed
        else:
            info = config.get("site_info") if isinstance(config, dict) else None
            value = info.get("disallow_charge_from_grid_with_solar_installed", False) if isinstance(info, dict) else None
        return value if type(value) is bool else None

    async def prepare(self, baseline, before_write, *, write_intent):
        """Enable an owned optimiser setting before any battery or tariff write."""
        if (self.direction == "discharge"
                and not await self._prepare_export_limit(baseline, before_write, write_intent)):
            return False
        if baseline.get("grid_charge_blocked") is True:
            field = "disallow_charge_from_grid_with_solar_installed"
            checked = None
            fence = await self._owned_before(baseline, before_write)()
            def owned(config):
                nonlocal checked
                checked = deepcopy(config)
                info = config.get("site_info", {}) if isinstance(config, dict) else {}
                return (self.direction == "charge" and self.planning_request
                        and self.config().get("optimization_allow_grid_charge") is True
                        and info.get(field) is True
                        and config.get("default_real_mode") == baseline["mode"]
                        and info.get("backup_reserve_percent") == baseline["reserve"]
                        and self.authority())
            async def record_grid_intent(until):
                nonlocal fence
                fence = await self._owned_before(baseline, before_write)(checked)
                await write_intent("grid_charge", until)
            def submit():
                fence()
                if checked is None or not owned(checked) or not self._forcing_permitted(checked):
                    raise NativeMaxChargeError("Grid charge setup policy changed")
            if not await self._mutate(self.client._transport.write_config(self.client._din,
                    {"site_info." + field: False}, before_write=submit,
                    validate_config=owned,
                    before_submit=record_grid_intent)):
                return False
            current = await self.client._transport.read_config(self.client._din)
            if not isinstance(current, dict) or self._grid_value(current) is not False:
                return False
            await write_intent("local_confirmed")
        self._grid_charge_ready = True
        return await self.guard()

    async def prepare_after_claim(self, baseline, before_write, *, write_intent):
        """Write omitted export permission only after full cap coexistence proof."""
        if baseline.get("export_permission_untracked") is not True:
            return True
        if not await self._write_cloud_export(
                "battery_ok", self._owned_before(baseline, before_write),
                write_intent, require_readback=False):
            return False
        self._export_untracked_ready = True
        return True

    async def kick(self, baseline, before_write, *, deadline, write_intent):
        """Optional one-shot pulse, never a renewable local controller."""
        if not self.startup_kick:
            return
        if baseline.get("export_permission_untracked") is True and not self._export_untracked_ready:
            raise NativeMaxChargeError("Native export preparation was not confirmed")
        if await self.guard() is not True:
            raise NativeMaxChargeError("Startup kick policy changed")
        from .hybrid_policy import startup_watts
        config = dict(self.config())
        for direction in ("charge", "discharge"):
            config[f"gateway_{direction}_limit_w"] = getattr(self.client, f"dispatch_{direction}_limit_w", None)
        watts = startup_watts(self.direction, self._snapshot, config)
        seconds = min(30, math.floor(deadline - self.clock()))
        if watts is None or seconds < 1:
            return
        async def submitted(until):
            await write_intent("kick", (until, seconds, watts))
        fence = await before_write()
        try:
            confirmed = await self._mutate(self.client.dispatch_battery_power(watts, seconds,
                before_write=fence, before_submit=submitted))
        except Exception:
            # An optional pulse failure may still have executed. Reconcile its
            # acceptance window before the session attempts explicit resume.
            await write_intent("wait_local")
            return
        if confirmed is True:
            await write_intent("local_confirmed")

    async def resume(self, fence, *, write_intent):
        fence()
        confirmed = await self._mutate(self.client.resume_battery_operation(before_write=fence,
            before_submit=lambda until: write_intent("local", until)))
        if confirmed is True:
            await write_intent("local_confirmed")
        return confirmed

    async def _write_config(self, mode, reserve, before_write, baseline, write_intent):
        fence = await before_write()
        fence()
        checked_config = None
        def owned(config):
            nonlocal checked_config
            checked_config = deepcopy(config)
            info = config.get("site_info") if isinstance(config, dict) else None
            return (isinstance(info, dict) and config.get("default_real_mode") in
                    ("autonomous", "self_consumption", baseline["mode"])
                    and info.get("backup_reserve_percent") in (reserve, baseline["reserve"])
                    and (self.direction != "discharge"
                         or (baseline.get("export_permission_untracked") is True
                             and self._export_untracked_ready
                             and (self._export_rule(config) == "battery_ok"
                                  or self._can_prepare_untracked_export(config)))
                         or (baseline.get("export_permission_untracked") is not True
                             and self._export_rule(config) in (baseline["export_rule"], "battery_ok")))
                    and self.authority())
        async def record_config_intent(until):
            nonlocal fence
            fence = await before_write(checked_config)
            await write_intent("local", until)
        def checked_fence():
            fence()
            if checked_config is None or not self._forcing_permitted(checked_config):
                raise NativeMaxChargeError("Native Max policy changed before config submission")
        updates = {"default_real_mode": mode, "site_info.backup_reserve_percent": reserve}
        if self.direction == "discharge" and baseline.get("export_rule_source", "local") == "local":
            updates["site_info.customer_preferred_export_rule"] = "battery_ok"
        if not await self._mutate(self.client._transport.write_config(self.client._din,
                updates,
                before_write=checked_fence, validate_config=owned,
                before_submit=record_config_intent)):
            return False
        current = await self.client._transport.read_config(self.client._din)
        if self.direction == "discharge" and baseline.get("export_rule_source") in ("cloud", "untracked"):
            await self._observe_export_rule(current, require_cloud=True)
        confirmed = (isinstance(current, dict) and current.get("default_real_mode") == mode
                and isinstance(current.get("site_info"), dict)
                and current["site_info"].get("backup_reserve_percent") == reserve
                and (self.direction != "discharge" or self._export_rule(current) == "battery_ok"
                     or (baseline.get("export_permission_untracked") is True
                         and self._export_untracked_ready and self._can_prepare_untracked_export(current))))
        if confirmed:
            await write_intent("local_confirmed")
        return confirmed

    async def _upload(self, tariff, target, before_write, write_intent):
        intent_recorded = False
        async def submitted():
            nonlocal intent_recorded
            await before_write()
            await write_intent("tariff", target)
            intent_recorded = True
            # Storage must not extend a policy/identity grant.
            return await before_write()
        async def upload():
            try:
                return await self.upload(tariff, submitted)
            except NativeMaxTariffNotSubmitted:
                if intent_recorded:
                    await write_intent("tariff_not_submitted", target)
                return False
            except NativeMaxTariffRejected:
                if intent_recorded:
                    await write_intent("tariff_rejected", target)
                return False
        # Record definite non-submission/rejection inside the provider task.
        # A revoked caller still drains that task before restoring, so it must
        # not lose this outcome when _mutate re-raises its cancellation.
        # All uncertain outcomes retain their existing journal and ownership.
        confirmed = await self._mutate(upload())
        if confirmed is True:
            await write_intent("tariff_confirmed")
        return confirmed

    async def _prepare_export_limit(self, baseline, before_write, write_intent):
        """Tighten, never raise, the fresh native cap before a forcing tariff."""
        if self.direction != "discharge":
            return True
        original, target = baseline["export_limit"], baseline["force_export_limit"]
        def owned(config):
            info = config.get("site_info", {}) if isinstance(config, dict) else {}
            observed = info.get("min_site_meter_power_ac")
            configured = self.config().get("optimization_max_grid_export_w")
            return (observed in (original, target)
                    and self._forcing_permitted(config, preparing=True)
                    and (configured is None or -target * 1000 <= configured))
        if target != original and not self._export_limit_ready:
            fence = await before_write()
            checked = None
            def validate(config):
                nonlocal checked
                checked = config
                return owned(config)
            def submit():
                fence()
                if checked is None or not owned(checked):
                    raise NativeMaxChargeError("Native export limit policy changed")
            if not await self._mutate(self.client._transport.write_config(self.client._din,
                    {"site_info.min_site_meter_power_ac": target}, before_write=submit,
                    validate_config=validate,
                    before_submit=lambda until: write_intent("local", until))):
                return False
        current = await self.client._transport.read_config(self.client._din)
        if not isinstance(current, dict):
            return False
        # The write readback has no independent provenance. Acquire a complete
        # no-argument snapshot and require exact config equality before the
        # coexisting/forcing proof; get_control_snapshot(raw) deliberately
        # leaves config provenance unknown and cannot authorize this boundary.
        started = self.monotonic()
        sample = asyncio.wait_for(self.client.get_snapshot(), timeout=10)
        # The cap write and its slow readback can outlive the cloud export
        # proof taken before them (ticket #236). Re-read it alongside the
        # snapshot so both proofs share one window; adverse reads still deny.
        fresh, _ = await asyncio.gather(
            sample, self._observe_export_rule(current), return_exceptions=True)
        if isinstance(fresh, BaseException):
            raise fresh
        fresh_config = fresh.raw.get("config") if isinstance(fresh.raw, dict) else None
        if fresh_config != current:
            return False
        self._snapshot = fresh
        self._observed_at = self._sample_started(fresh, started)
        if (not 0 <= self.monotonic() - self._observed_at <= 5
                or not owned(current)
                or not self._forcing_permitted(current, require_export_limit=True)):
            return False
        await write_intent("local_confirmed")
        self._export_limit_ready = True
        return True

    async def restore_limits(self, baseline, before_write, *, write_intent):
        """Keep the tightened cap through physical settling; restore only ours."""
        if baseline.get("direction") != "discharge" or not any(
                field in baseline for field in ("export_limit", "force_export_limit")):
            return True  # Journals from before temporary native limits.
        try:
            original = _signed_export_limit(baseline.get("export_limit"))
            target = _signed_export_limit(baseline.get("force_export_limit"))
        except ValueError:
            return False  # Keep cleanup for incomplete or malformed cap journals.
        if original == target:
            return True
        await write_intent("wait_local")
        field = "min_site_meter_power_ac"
        if self.current_identity() != self.identity or not self.client.local_access_enabled:
            return False
        current = await self.client._transport.read_config(self.client._din)
        expected_export = None
        cloud_export = baseline.get("export_rule_source") == "cloud"
        if cloud_export:
            self._cloud_export_owned = True
            expected_export = await self._observe_export_rule(current, require_cloud=True)
            if expected_export is None:
                return False
        observed = current.get("site_info", {}).get(field) if isinstance(current, dict) else None
        try:
            _signed_export_limit(observed)
        except ValueError:
            return False
        if observed != target:
            return True  # Already restored or edited externally.
        fence = await before_write()
        def checked():
            if self.current_identity() != self.identity or not self.client.local_access_enabled:
                raise NativeMaxChargeError("Native export limit cleanup identity changed")
            fence()
        if not await self._mutate(self.client._transport.write_config(self.client._din,
                {"site_info." + field: original}, before_write=checked,
                validate_config=lambda config: config.get("site_info", {}).get(field) == target
                    and (not cloud_export or self._export_rule(config) == expected_export),
                before_submit=lambda until: write_intent("local", until))):
            return False
        current = await self.client._transport.read_config(self.client._din)
        observed = current.get("site_info", {}).get(field) if isinstance(current, dict) else None
        try:
            _signed_export_limit(observed)
        except ValueError:
            return False
        if observed != original:
            return False
        if cloud_export and await self._observe_export_rule(current, require_cloud=True) is None:
            return False
        await write_intent("local_confirmed")
        return True

    async def apply(self, baseline, before_write, *, write_intent):
        if baseline.get("export_permission_untracked") is True and not self._export_untracked_ready:
            return False
        if not await self._prepare_export_limit(baseline, before_write, write_intent):
            return False
        before_write = self._owned_before(baseline, before_write)
        if self.direction == "discharge" and baseline.get("export_rule_source") == "cloud":
            self._cloud_export_owned = True
            current = await self.client._transport.read_config(self.client._din)
            observed = await self._observe_export_rule(current, require_cloud=True)
            if observed not in (baseline["export_rule"], "battery_ok"):
                return False
            if observed != "battery_ok" and not await self._write_cloud_export(
                    "battery_ok", before_write, write_intent):
                return False
        if not await self._upload(deepcopy(baseline["forcing_tariff"]), "forcing", before_write, write_intent):
            return False
        return await self._write_config("autonomous", baseline.get("force_reserve", 100),
                                        before_write, baseline, write_intent)

    async def _restore_normal_tariff(self, baseline, cleanup_fence, write_intent):
        """Reconcile the configured live tariff under the durable session owner.

        This is a normal controller upload, not a replay of historic prices.
        Its authority comes from the configured controller and exact claim,
        rather than the provider's current prices or temporary tariff code.
        """
        fresh_current = None
        retry_normal = False

        def amber_normal(tariff):
            return (isinstance(tariff, dict) and tariff.get("code") == "POWER_SYNC:AMBER"
                    and bool(self.restorable(tariff)))

        def retry_basis(observed):
            return (self._matches(baseline["forcing_tariff"], observed)
                    or amber_normal(observed) or self._own_force_tariff(observed))

        # Optimizer refreshes may move the journal's stop deadline without
        # extending or replacing its durable site lease. Pin that exact lease
        # throughout cleanup, and require it to contain the earlier stop time.
        cleanup_claim = deepcopy(self.budget.native_max_claim(self.site))

        def allowed():
            claim = self.budget.native_max_claim(self.site)
            lease_deadline = claim.get("expires_at") if claim else None
            stop_deadline = baseline.get("_expires_at")
            deadline_contained = (
                type(lease_deadline) in (int, float)
                and type(stop_deadline) in (int, float)
                and math.isfinite(lease_deadline) and math.isfinite(stop_deadline)
                and stop_deadline <= lease_deadline
            )
            if (self.current_identity() != self.identity or not self.client.local_access_enabled
                    or not callable(self.normal_tariff_allowed)
                    or self.normal_tariff_allowed() is not True
                    or not claim or claim.get("token") != baseline.get("_session_id")
                    or claim.get("entry_id") != self.entry_id
                    or not deadline_contained or claim != cleanup_claim
                    or claim.get("direction", "charge") != baseline.get("direction", "charge")
                    or (fresh_current is not None and fresh_current() is not True)):
                raise NativeMaxChargeError("Native Max live tariff cleanup authority changed")

        async def before_normal_upload():
            fence = await cleanup_fence()
            def checked():
                fence()
                allowed()
            checked()
            if retry_normal:
                # A fresh configured normal tariff may replace this owner's
                # force or another normal Amber revision, never a foreign
                # temporary tariff or an unreadable provider state.
                observed = await self.read_tariff()
                checked()
                if not retry_basis(observed):
                    raise NativeMaxChargeError("Native Max normal tariff retry readback changed")
            return checked

        await before_normal_upload()
        pending = baseline.get("_tariff_intent")
        previous = baseline.get("_normal_tariff")
        if pending:
            # An uncertain force POST must reconcile before any replacement.
            # A failed normal Amber replacement can retry under this exact
            # owner when fresh readback is owned force or normal Amber. Both
            # normal revisions relinquish forcing; keep the intent until the
            # newly persisted target has actually been confirmed.
            target = (baseline["forcing_tariff"] if pending == "forcing"
                      else previous or baseline["tariff"])
            observed = await self.read_tariff()
            await before_normal_upload()
            if self._matches(target, observed):
                await write_intent("tariff_confirmed")
                if pending == "baseline" and previous:
                    return True
            elif pending == "baseline" and retry_basis(observed) and (
                    amber_normal(previous) or self._own_force_tariff(observed)):
                # A snapshot baseline restore journals no normal revision. A
                # leftover PowerSync force tariff still proves that upload did
                # not land, and waiting for it would block forever (ticket 244).
                retry_normal = True
            elif pending == "baseline" and self._owner_tariff(observed):
                # The owner set their own rate plan (for example in the Tesla
                # app) while our normal restore was uncertain. Cleanup only
                # existed to end PowerSync's forcing, which that plan already
                # did, and it must not overwrite the owner's choice. Release
                # the tariff field; the normal tariff sync owns it again.
                _LOGGER.warning(
                    "Native Max tariff cleanup released: the site's rate plan was changed outside "
                    "PowerSync (code %s); normal tariff sync takes over", observed.get("code"))
                await write_intent("tariff_confirmed")
                return True
            else:
                _LOGGER.debug("Native Max normal tariff cleanup waits for an uncertain %s tariff upload; "
                              "gateway tariff code is %s", pending,
                              observed.get("code") if isinstance(observed, dict) else None)
                return False

        result = await asyncio.wait_for(self.normal_tariff_source(), timeout=20)
        if not isinstance(result, tuple) or len(result) != 2 or not callable(result[1]):
            raise NativeMaxChargeError("Current normal tariff is unavailable")
        tariff, fresh_current = result
        await before_normal_upload()
        if (not isinstance(tariff, dict) or not tariff or not self.restorable(tariff)
                or (retry_normal and not amber_normal(tariff))):
            raise NativeMaxChargeError("Current normal tariff is unavailable")
        # Persist the exact replacement before recording submission, so a
        # restart can reconcile that POST without replaying yesterday's rates.
        await write_intent("normal_tariff_retry" if retry_normal else "normal_tariff", tariff)
        return await self._upload(deepcopy(tariff), "baseline", before_normal_upload, write_intent)

    def _owner_tariff(self, observed):
        """A complete rate plan that no PowerSync controller wrote."""
        if not isinstance(observed, dict) or not observed or not self.restorable(observed):
            return False
        code = observed.get("code")
        if isinstance(code, str) and code.upper().startswith(("POWER_SYNC", "CHARGE_", "DISCHARGE_")):
            return False
        check = self.powersync_force_tariff
        return not (callable(check) and check(observed) is True)

    def _own_force_tariff(self, observed):
        """A PowerSync force tariff left by an earlier session of this entry.

        Its own cleanup cannot finish while this one holds control, so waiting
        for it would block forever (ticket 244). Replacing it with the live
        normal tariff is the restore both sessions want.
        """
        check = self.powersync_force_tariff
        return (callable(check) and isinstance(observed, dict) and bool(observed)
                and check(observed) is True and not self.restorable(observed))

    def _log_restore_blocked(self, reason, **details):
        """Say which cleanup step is still unconfirmed, once per distinct cause.

        Restore retries repeat on a paced schedule; only a change of cause is
        a warning so a long outage leaves one actionable line, not a flood.
        """
        summary = (reason, tuple(sorted((k, repr(v)) for k, v in details.items())))
        level = logging.DEBUG if summary == getattr(self, "_last_restore_block", None) else logging.WARNING
        self._last_restore_block = summary
        _LOGGER.log(level, "Native Max restore not confirmed: %s %s", reason,
                    " ".join(f"{k}={v}" for k, v in details.items()))

    async def restore(self, baseline, before_write, *, write_intent):
        """Release each owned field independently; retain uncertain cleanup.

        Snapshot restoration preserves foreign fields. An explicitly configured
        live tariff source instead authorizes its normal schedule upload under
        the exact durable owner, independently of historical tariff prices.
        Cleanup progress is part of the session's existing durable journal.
        """
        progress = deepcopy(baseline.get("_cleanup", {}))
        pending_tariff = baseline.get("_tariff_intent")
        cloud_export = baseline.get("export_rule_source") == "cloud"
        pending_export = baseline.get("_export_intent")
        # Native discharge needs battery_ok. When that was already the
        # original preference, no export change is owned and there is nothing
        # to restore, so an unavailable cloud readback must not strand cleanup.
        export_unowned = (cloud_export and baseline.get("direction", "charge") == "discharge"
                          and baseline.get("export_rule") == "battery_ok"
                          and baseline.get("export_permission_untracked") is not True
                          and not pending_export and not baseline.get("_export_conflict", False))
        self._cloud_export_owned = cloud_export
        self._export_conflict = self._export_conflict or baseline.get("_export_conflict", False)

        async def checkpoint(**changes):
            progress.update(changes)
            await before_write(progress)

        async def cleanup_fence():
            fence = await before_write()
            def checked():
                if self.current_identity() != self.identity or not self.client.local_access_enabled:
                    raise NativeMaxChargeError("Native Max paired cleanup identity changed")
                fence()
            checked()
            return checked

        def value(config, field):
            if field == "site_info.disallow_charge_from_grid_with_solar_installed":
                return self._grid_value(config)
            for key in field.split("."):
                config = config.get(key) if isinstance(config, dict) else None
            return config

        def matches(observed, expected):
            return (observed is expected if type(expected) is bool else observed == expected)

        async def write_field(field, target, expected):
            expected_export = None
            preserved_export = None
            if cloud_export:
                current = await self.client._transport.read_config(self.client._din)
                preserved_export = value(current, "site_info.customer_preferred_export_rule")
                expected_export = await self._observe_export_rule(current, require_cloud=True)
                await write_intent("export_conflict", self._export_conflict)
                if self._export_conflict:
                    return False, None
            fence = await cleanup_fence()
            def owned(config):
                return (matches(value(config, field), expected)
                        and (not cloud_export or (self._export_rule(config) == expected_export
                            if expected_export is not None else
                            value(config, "site_info.customer_preferred_export_rule") == preserved_export)))
            try:
                written = await self._mutate(self.client._transport.write_config(self.client._din,
                    {field: target}, before_write=fence, validate_config=owned,
                    before_submit=lambda until: write_intent("local", until)))
            except BaseException:
                # No subsequent read/checkpoint may outrun a signed full-config
                # envelope which can still be accepted after the HTTP timeout.
                await write_intent("wait_local")
                raise
            observed = await self.client._transport.read_config(self.client._din)
            if written and isinstance(observed, dict) and matches(value(observed, field), target):
                await write_intent("local_confirmed")
            else:
                await write_intent("wait_local")
                observed = await self.client._transport.read_config(self.client._din)
            if not isinstance(observed, dict):
                return False, None
            return written and matches(value(observed, field), target), value(observed, field)

        async def release_field(label, field, original, owned):
            if progress.get(label):
                return
            try:
                current = await self.client._transport.read_config(self.client._din)
            except Exception as err:
                _LOGGER.debug("Native Max %s: gateway config read failed (%s)", label, type(err).__name__)
                return
            if not isinstance(current, dict):
                _LOGGER.debug("Native Max %s: gateway config readback unavailable", label)
                return
            observed = value(current, field)
            if observed is None or (type(owned) is bool and type(observed) is not bool):
                _LOGGER.debug("Native Max %s: %s missing from gateway readback", label, field)
                return
            if observed != owned or observed == original:
                # Already restored or changed externally: relinquish this field.
                await checkpoint(**{label: True})
                return
            try:
                success, observed = await write_field(field, original, owned)
            except Exception as err:
                _LOGGER.debug("Native Max %s: restore write of %s failed (%s)", label, field, type(err).__name__)
                return
            if success or (observed is not None and observed != owned):
                await checkpoint(**{label: True})
            else:
                _LOGGER.debug("Native Max %s: %s still reads %r after restore write (target %r)",
                              label, field, observed, original)

        await cleanup_fence()
        if baseline.get("_grid_charge_intent") is True:
            await release_field("grid_released", "site_info.disallow_charge_from_grid_with_solar_installed",
                                True, False)
        # Remove the owned reserve even when tariff readback is unavailable.
        await release_field("reserve_released", "site_info.backup_reserve_percent",
                            baseline["reserve"], baseline.get("force_reserve", 100))
        if baseline.get("direction", "charge") == "discharge":
            if baseline.get("export_permission_untracked") is True:
                if pending_export:
                    try:
                        current = await self.client._transport.read_config(self.client._din)
                        observed = await self._observe_export_rule(current, require_cloud=True)
                        if observed == pending_export:
                            await write_intent("export_confirmed")
                            pending_export = None
                    except Exception:
                        pass
                if not pending_export:
                    # No original preference was captured. Keep the accepted
                    # export selection and restore only settings we owned.
                    await checkpoint(export_released=True)
            elif export_unowned:
                await checkpoint(export_released=True)
            elif cloud_export:
                try:
                    current = await self.client._transport.read_config(self.client._din)
                    observed = await self._observe_export_rule(current, require_cloud=True)
                    await write_intent("export_conflict", self._export_conflict)
                    if pending_export and observed == pending_export:
                        await write_intent("export_confirmed")
                        pending_export = None
                    if not pending_export and not progress.get("export_released"):
                        if observed in EXPORT_RULES and (observed != "battery_ok"
                                or observed == baseline["export_rule"]):
                            await checkpoint(export_released=True)
                        elif observed == "battery_ok" and await self._write_cloud_export(
                                baseline["export_rule"], cleanup_fence, write_intent, restoring=True):
                            await checkpoint(export_released=True)
                except Exception:
                    pass
            elif baseline["export_rule"] == "battery_ok":
                # Native discharge did not change this permission. There is
                # nothing to restore even if the optional readback disappears;
                # preserve any later external edit without writing the field.
                await checkpoint(export_released=True)
            else:
                await release_field("export_released", "site_info.customer_preferred_export_rule",
                                    baseline["export_rule"], "battery_ok")
        live_tariff = (callable(self.normal_tariff_source)
                       and callable(self.normal_tariff_allowed)
                       and self.normal_tariff_allowed() is True)
        try:
            tariff = await self.read_tariff()
        except Exception:
            tariff = None
        if (progress.get("tariff_released") and isinstance(tariff, dict) and tariff
                and not self.restorable(tariff)):
            await checkpoint(tariff_released=False)
        if pending_tariff and not live_tariff:
            target = (baseline["forcing_tariff"] if pending_tariff == "forcing"
                      else baseline.get("_normal_tariff") or baseline["tariff"])
            if self._matches(target, tariff):
                # A unique late forcing tariff, or the baseline after an owned
                # restoration, proves this one submitted attempt arrived.
                await write_intent("tariff_confirmed")
                pending_tariff = None
            elif pending_tariff == "baseline" and not baseline.get("_normal_tariff") and (
                    self._matches(baseline["forcing_tariff"], tariff)
                    or self._own_force_tariff(tariff)):
                # The site still shows a PowerSync force tariff, so the
                # uncertain snapshot restore did not land. Waiting for its
                # readback would block forever (ticket 236); resubmit below.
                # A late arrival of the first attempt is the same baseline.
                # A journaled normal Amber revision is never replayed here.
                await write_intent("tariff_not_submitted", "baseline")
                pending_tariff = None
            elif (pending_tariff == "baseline" and not baseline.get("_normal_tariff")
                    and self._owner_tariff(tariff)):
                # The owner's own rate plan already ended forcing; never
                # overwrite it. Normal tariff sync owns the field again.
                _LOGGER.warning(
                    "Native Max tariff cleanup released: the site's rate plan was changed outside "
                    "PowerSync (code %s); normal tariff sync takes over", tariff.get("code"))
                await write_intent("tariff_confirmed")
                pending_tariff = None
        if (not live_tariff and not pending_tariff and isinstance(tariff, dict) and tariff
                and self.restorable(tariff) and not self._matches(baseline["forcing_tariff"], tariff)):
            # A different temporary controller tariff is still unresolved;
            # only a normal external tariff can release this cleanup owner.
            await checkpoint(tariff_released=True)

        if not progress.get("mode_released"):
            if baseline["mode"] != "autonomous":
                await release_field("mode_released", "default_real_mode", baseline["mode"], "autonomous")
            elif not progress.get("mode_disarmed") and not progress.get("tariff_released"):
                try:
                    current = await self.client._transport.read_config(self.client._din)
                except Exception:
                    current = None
                mode = value(current, "default_real_mode")
                if mode == "autonomous":
                    # Persist ownership of the temporary disarm before writing
                    # it, so a restart can finish the original mode restoration.
                    await checkpoint(mode_disarmed=True)
                    try:
                        await write_field("default_real_mode", "self_consumption", "autonomous")
                    except Exception:
                        pass
                elif mode is not None:
                    await checkpoint(mode_released=True)
            elif not progress.get("mode_disarmed"):
                await checkpoint(mode_released=True)
            if progress.get("mode_disarmed") and not progress.get("tariff_released"):
                try:
                    await write_field("default_real_mode", "self_consumption", "autonomous")
                except Exception:
                    pass

        if live_tariff:
            if not await self._restore_normal_tariff(baseline, cleanup_fence, write_intent):
                self._log_restore_blocked("normal tariff upload was not confirmed",
                                          pending_tariff=pending_tariff, cleanup=progress)
                return False
            await checkpoint(tariff_released=True)
            pending_tariff = None

        if not live_tariff and not progress.get("tariff_released") and not pending_tariff:
            async def before_tariff_restore():
                observed = await self.read_tariff()
                if (isinstance(observed, dict) and observed
                        and not self._matches(baseline["forcing_tariff"], observed)
                        and not self._own_force_tariff(observed)):
                    raise NativeMaxChargeError("Native Max tariff changed before restore")
                return await cleanup_fence()
            try:
                target = baseline.get("_normal_tariff") or baseline["tariff"]
                await self._upload(deepcopy(target), "baseline", before_tariff_restore, write_intent)
            except Exception:
                pass
            try:
                observed = await self.read_tariff()
                if (isinstance(observed, dict) and observed and self.restorable(observed)
                        and not self._matches(baseline["forcing_tariff"], observed)):
                    await checkpoint(tariff_released=True)
            except Exception:
                pass

        if progress.get("mode_disarmed") and progress.get("tariff_released"):
            await release_field("mode_released", "default_real_mode", baseline["mode"], "self_consumption")
        fields = ["mode_released", "reserve_released", "tariff_released"]
        if baseline.get("_grid_charge_intent") is True:
            fields.append("grid_released")
        if baseline.get("direction", "charge") == "discharge":
            fields.append("export_released")
        if cloud_export and not export_unowned:
            try:
                current = await self.client._transport.read_config(self.client._din)
                observed = await self._observe_export_rule(current, require_cloud=True)
                await write_intent("export_conflict", self._export_conflict)
                if observed is None:
                    self._log_restore_blocked("cloud export rule readback unavailable", cleanup=progress)
                    return False
            except Exception as err:
                self._log_restore_blocked("cloud export rule check failed", error=type(err).__name__,
                                          cleanup=progress)
                return False
        unreleased = [field for field in fields if not progress.get(field)]
        if pending_tariff or pending_export or unreleased:
            self._log_restore_blocked("settings still unconfirmed", unreleased=unreleased,
                                      pending_tariff=pending_tariff, pending_export=pending_export,
                                      export_conflict=self._export_conflict)
            return False
        self._last_restore_block = None
        return True
