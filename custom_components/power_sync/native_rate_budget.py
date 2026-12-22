"""Durable, shared prospective EV demand for rate-only native windows.

The journal is also the global VIN/provider identity claim. A timeout never
releases an uncertain current setting. Device I/O happens outside this lock;
callers must fence the returned revision after every device await.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
import math
import time
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)

RUNTIME_KEY = "power_sync_native_rate_budget"
# An away reading must hold this long before an away car's reservation goes.
AWAY_SETTLE_SECONDS = 120
# Longest gap between the two BLE receipts that prove a car stopped.
LOCAL_STOP_PAIR_SECONDS = 15 * 60


def vin_label(vin):
    """Short vehicle label for support logs; never the full VIN."""
    text = str(vin or "")
    return f"...{text[-4:]}" if len(text) > 4 else (text or "unknown")


def site_identity(entry):
    config = {**entry.data, **entry.options}
    site = config.get("powerwall_local_energy_site_id") or config.get("tesla_energy_site_id")
    return str(site) if site is not None else None


def provider_device(identity):
    """Start switches and amp setters on one provider device are one car."""
    parts = identity.split(":", 3)
    return ":".join(parts[:3]) if len(parts) == 4 else identity


def managed_devices(record):
    return {provider_device(value) for value in record.get("identities", [record["identity"]])}


def native_max_ev_coexistence(maximum):
    """Return only an explicit, persisted site-controller coexistence grant."""
    return isinstance(maximum, dict) and maximum.get("ev_coexistence") is True


class SharedRateBudget:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        self.entries = {}
        self.managed = {}
        self.armed_sites = set()
        self.observed = {}
        self.lock = asyncio.Lock()
        self.loaded = False
        self.revision = 0
        self.admission_locks = {}
        self.storage_tasks = set()
        self.provider_tasks = {}
        self.managed_tasks = {}
        self.managed_settle = {}
        self.managed_local_settle = {}
        self.managed_away_settle = {}

    async def drain_storage(self):
        while self.storage_tasks:
            await asyncio.gather(*tuple(self.storage_tasks), return_exceptions=True)

    def admission_lock(self, site):
        return self.admission_locks.setdefault(site, asyncio.Lock())

    async def load(self):
        async with self.lock:
            if self.loaded:
                return
            data = await self.store.async_load()
            entries = data.get("entries", {}) if isinstance(data, dict) else {}
            if not isinstance(entries, dict):
                raise ValueError("Native rate reservation journal is invalid")
            self._validate(entries)
            managed = data.get("managed", {}) if isinstance(data, dict) else {}
            if not isinstance(managed, dict):
                raise ValueError("Managed EV reservation journal is invalid")
            for record in managed.values():
                if (not isinstance(record, dict) or not isinstance(record.get("site"), str)
                        or not isinstance(record.get("identity"), str)
                        or not isinstance(record.get("reserved_w"), (int, float))
                        or not math.isfinite(record["reserved_w"]) or record["reserved_w"] < 0):
                    raise ValueError("Managed EV reservation journal is invalid")
                if (not isinstance(record.get("identities", [record["identity"]]), list)
                        or not all(isinstance(identity, str) for identity in record.get("identities", [record["identity"]]))):
                    raise ValueError("Managed EV reservation identities are invalid")
            native_devices = {provider_device(session["identity"])
                for entry in entries.values() for session in entry.get("sessions", {}).values()}
            native_vins = {vin for entry in entries.values() for vin in entry.get("sessions", {})}
            if any(vin in native_vins or managed_devices(record) & native_devices for vin, record in managed.items()):
                raise ValueError("Conflicting native and managed vehicle claims")
            self.entries = deepcopy(entries)
            self.managed = deepcopy(managed)
            self.loaded = True

    def native_max_claim(self, site):
        """Return the distinct durable native-Max barrier, never an EV arm."""
        return next((entry["native_max"] for entry in self.entries.values()
                     if entry.get("site") == site and entry.get("native_max")), None)

    async def claim_native_max(self, entry_id, site, token, deadline, direction="charge",
                               ev_coexistence=False, preparing=False):
        """Atomically claim a direction-specific native Max site owner."""
        await self.load()
        task = asyncio.create_task(self._claim_native_max(
            entry_id, site, token, deadline, direction, ev_coexistence, preparing))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        return await asyncio.shield(task)

    async def _claim_native_max(self, entry_id, site, token, deadline, direction,
                                ev_coexistence, preparing):
        if (not isinstance(entry_id, str) or not entry_id or not isinstance(site, str) or not site
                or not isinstance(token, str) or not token or isinstance(deadline, bool)
                or not isinstance(deadline, (int, float)) or not math.isfinite(deadline)
                or direction not in ("charge", "discharge") or type(ev_coexistence) is not bool
                or type(preparing) is not bool
                or (preparing and direction != "discharge")):
            raise ValueError("Invalid native Max site claim")
        async with self.lock:
            key = f"native_max:{entry_id}"
            old = self.entries.get(key)
            if old:
                maximum = old.get("native_max", {})
                same_owner = (old.get("site") == site and maximum.get("token") == token
                    and maximum.get("expires_at") == deadline
                    and maximum.get("direction", "charge") == direction)
                if not same_owner:
                    return False
                if self.clock() >= deadline or self.clock() >= maximum.get("expires_at", deadline):
                    return False
                old_coexistence = native_max_ev_coexistence(maximum)
                old_preparing = maximum.get("preparing", False)
                if (type(old_preparing) is not bool
                        or (old_coexistence and not ev_coexistence)
                        or (preparing and ev_coexistence)):
                    return False
                if old_coexistence == ev_coexistence and old_preparing == preparing:
                    return True
                # The only permitted transition is the exact owner completing
                # its bounded export-cap preparation.  Never downgrade a live
                # coexistence capability or upgrade before readback proof.
                if not (not old_coexistence and ev_coexistence
                        and old_preparing and not preparing):
                    return False
                entries = deepcopy(self.entries)
                entries[key]["native_max"]["ev_coexistence"] = True
                entries[key]["native_max"]["preparing"] = False
                self._validate(entries)
                await self.store.async_save({"entries": entries, "managed": self.managed})
                self.entries = entries
                self.revision += 1
                return True
            maximum = self.native_max_claim(site)
            if (self.clock() >= deadline or maximum
                    or (not ev_coexistence and (
                        self.site_armed(site)
                        or (not preparing
                            and any(record.get("site") == site for record in self.managed.values()))))):
                return False
            entries = deepcopy(self.entries)
            entries[key] = {"site": site, "sessions": {}, "native_max": {
                "entry_id": entry_id, "token": token, "expires_at": deadline,
                "direction": direction, "ev_coexistence": ev_coexistence,
                "preparing": preparing}}
            self._validate(entries)
            await self.store.async_save({"entries": entries, "managed": self.managed})
            self.entries = entries
            self.revision += 1
            return True

    async def release_native_max(self, entry_id, site, token, *, expected=None, before_release=None):
        """Release only the exact Max generation after native cleanup."""
        await self.load()
        task = asyncio.create_task(self._release_native_max(
            entry_id, site, token, expected=deepcopy(expected), before_release=before_release))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        return await asyncio.shield(task)

    async def _release_native_max(self, entry_id, site, token, *, expected=None, before_release=None):
        async with self.lock:
            key = f"native_max:{entry_id}"
            old = self.entries.get(key)
            if before_release is not None:
                before_release()
            if old is None:
                return True
            if old.get("site") != site or old.get("native_max", {}).get("token") != token:
                return False
            if expected is not None:
                claim = old.get("native_max", {})
                defaults = {"direction": "charge", "ev_coexistence": False, "preparing": False}
                if any(claim.get(field, defaults.get(field)) != value for field, value in expected.items()):
                    return False
            entries = deepcopy(self.entries)
            entries.pop(key)
            await self.store.async_save({"entries": entries, "managed": self.managed})
            self.entries = entries
            self.revision += 1
            if before_release is not None:
                before_release()
            return True

    @staticmethod
    def _validate(entries):
        vins, identities = set(), set()
        max_sites = set()
        max_by_site = {}
        for key, entry in entries.items():
            maximum = entry.get("native_max") if isinstance(entry, dict) else None
            if maximum is not None:
                if (not isinstance(maximum, dict) or not isinstance(entry.get("site"), str) or not entry["site"]
                        or not isinstance(maximum.get("entry_id"), str) or not maximum["entry_id"]
                        or key != f"native_max:{maximum['entry_id']}"
                        or not isinstance(maximum.get("token"), str) or not maximum["token"]
                        or isinstance(maximum.get("expires_at"), bool)
                        or not isinstance(maximum.get("expires_at"), (int, float))
                        or not math.isfinite(maximum["expires_at"])
                        or maximum.get("direction", "charge") not in ("charge", "discharge")
                        or type(maximum.get("ev_coexistence", False)) is not bool
                        or type(maximum.get("preparing", False)) is not bool
                        or (maximum.get("preparing", False)
                            and (maximum.get("direction", "charge") != "discharge"
                                 or maximum.get("ev_coexistence", False)))
                        or entry["site"] in max_sites):
                    raise ValueError("Native Max reservation journal is invalid")
                max_sites.add(entry["site"])
                max_by_site[entry["site"]] = maximum
        for entry in entries.values():
            if (isinstance(entry, dict) and entry.get("site") in max_sites
                    and entry.get("sessions")
                    and not native_max_ev_coexistence(max_by_site[entry["site"]])):
                raise ValueError("Native Max conflicts with native EV cleanup")
            if not isinstance(entry, dict) or not isinstance(entry.get("sessions", {}), dict):
                raise ValueError("Native rate reservation journal is invalid")
            for vin, session in entry.get("sessions", {}).items():
                if not isinstance(session, dict) or not isinstance(session.get("identity"), str):
                    raise ValueError("Native rate reservation identity is unavailable")
                key = str(vin).upper()
                identity = provider_device(session["identity"])
                if key in vins or identity in identities:
                    raise ValueError("Another PowerSync entry owns this vehicle")
                vins.add(key)
                identities.add(identity)
                unit = session.get("watts_per_amp")
                if not isinstance(unit, (int, float)) or isinstance(unit, bool) or not math.isfinite(unit) or unit <= 0:
                    raise ValueError("Native rate reservation power is unavailable")
                for field in ("baseline_amps", "attempted_amps"):
                    if type(session.get(field)) is not int or not 1 <= session[field] <= 80:
                        raise ValueError("Native rate reservation current is invalid")

    async def save_entry(self, entry_id, site, data):
        await self.load()
        task = asyncio.create_task(self._save_entry(entry_id, site, deepcopy(data)))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        # Cancellation of a caller cannot interrupt a durable commit while a
        # second controller publishes a conflicting revision.
        await asyncio.shield(task)

    async def _save_entry(self, entry_id, site, data):
        async with self.lock:
            if str(entry_id).startswith("native_max:") or data.get("native_max") is not None:
                raise ValueError("Native Max uses its own site admission")
            previous = self.entries.get(entry_id, {})
            if (data.get("sessions") and self.native_max_claim(site)
                    and not native_max_ev_coexistence(self.native_max_claim(site))):
                raise ValueError("Native Max owns this site's charging headroom")
            if previous.get("sessions") and previous.get("site") != site:
                raise ValueError("Native rate cleanup belongs to another site")
            entries = deepcopy(self.entries)
            entries[entry_id] = {**deepcopy(data), "site": site}
            self._validate(entries)
            for vin, session in data.get("sessions", {}).items():
                conflict = vin in self.managed or any(provider_device(session["identity"]) in
                    managed_devices(record) for record in self.managed.values())
                if conflict and vin not in previous.get("sessions", {}):
                    raise ValueError("Managed EV demand is not yet reconciled")
            await self.store.async_save({"entries": entries, "managed": self.managed})
            self.entries = entries
            self.revision += 1

    def observe(self, vin, *, watts, at, meter_at):
        if all(isinstance(v, (int, float)) and math.isfinite(v) for v in (watts, at, meter_at)):
            self.observed[vin] = (max(0.0, watts), at, meter_at)

    def unobserved_w(self, site, *, exclude_vin=None):
        if not self.loaded:
            return math.inf
        total = 0.0
        now = self.clock()
        for entry in self.entries.values():
            if entry.get("site") != site:
                continue
            for vin, session in entry.get("sessions", {}).items():
                if vin == exclude_vin:
                    continue
                amps = session["baseline_amps"] if session.get("recovering") else session.get("confirmed_amps", session["baseline_amps"])
                if session.get("uncertain"):
                    amps = max(amps, session["attempted_amps"])
                reserved = amps * session["watts_per_amp"]
                sample = self.observed.get(vin)
                # Old or unaligned car data cannot turn a reservation into
                # available battery headroom, including after a process restart.
                measured = 0.0
                if sample and 0 <= now-sample[1] <= 15 and 0 <= now-sample[2] <= 15 and abs(sample[1]-sample[2]) <= 5:
                    measured = sample[0]
                total += max(0.0, reserved-measured)
        if self.site_armed(site):
            for vin, record in self.managed.items():
                if vin == exclude_vin or record["site"] != site:
                    continue
                sample = self.observed.get(vin)
                measured = 0.0
                if sample and 0 <= now-sample[1] <= 15 and 0 <= now-sample[2] <= 15 and abs(sample[1]-sample[2]) <= 5:
                    measured = sample[0]
                total += max(0.0, record["reserved_w"]-measured)
        return total

    def measured_w(self, site):
        """Fresh, aligned measured draw of the cars this site reserves for."""
        now = self.clock()
        vins = {vin for entry in self.entries.values() if entry.get("site") == site
                for vin in entry.get("sessions", {})}
        vins |= {vin for vin, record in self.managed.items() if record.get("site") == site}
        total = 0.0
        for vin in vins:
            sample = self.observed.get(vin)
            if sample and 0 <= now-sample[1] <= 15 and 0 <= now-sample[2] <= 15 and abs(sample[1]-sample[2]) <= 5:
                total += sample[0]
        return total

    def site_armed(self, site):
        return site in self.armed_sites or any(entry.get("site") == site and entry.get("sessions")
                                             for entry in self.entries.values())

    def blocks_cloud_tariff_charge(self, site):
        """Whether cloud tariff control cannot accommodate this site's EV demand."""
        return bool(self.cloud_tariff_charge_block_reasons(site))

    def cloud_tariff_charge_block_reasons(self, site):
        """Name each check that refuses cloud tariff charging (diagnostics only)."""
        reasons = []
        if self.site_armed(site):
            reasons.append("native EV rate control is armed")
        if self.unobserved_w(site) > 0:
            reasons.append("reserved EV demand is not yet observed")
        managed = [vin_label(vin) for vin, record in self.managed.items()
                   if record.get("site") == site]
        if managed:
            reasons.append("managed EV reservation retained for " + ", ".join(sorted(managed)))
        return reasons

    def native_claimed(self, vin):
        return any(vin in entry.get("sessions", {}) for entry in self.entries.values())

    async def admit_managed(self, vin, record, evidence, valid):
        """Atomically commit prospective demand before a managed submission.

        ``evidence`` is a fresh aligned physical snapshot. Only a current
        reduction may proceed without additional available power; starts
        always reserve their full prospective draw.
        """
        await self.load()
        task = asyncio.create_task(self._admit_managed(vin, deepcopy(record), evidence, valid))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The provider cannot have been called before admission returns.
            # Let its commit settle, then remove only this unsent attempt.
            ticket = await asyncio.shield(task)
            if ticket is not None:
                await self.abort_managed(ticket)
            raise

    async def _admit_managed(self, vin, record, evidence, valid):
        async with self.lock:
            if (not isinstance(record.get("site"), str) or not isinstance(record.get("identity"), str)
                    or not isinstance(record.get("reserved_w"), (int, float))
                    or isinstance(record["reserved_w"], bool) or not math.isfinite(record["reserved_w"])
                    or record["reserved_w"] < 0):
                raise ValueError("Invalid managed EV demand")
            if (not valid() or self.native_claimed(vin)
                    or any(provider_device(session["identity"]) == provider_device(record["identity"])
                        for entry in self.entries.values() for session in entry.get("sessions", {}).values())):
                return None
            maximum = self.native_max_claim(record["site"])
            if maximum:
                current, target = evidence.get("current_amps"), record.get("target_amps")
                direction = maximum.get("direction", "charge")
                coexistence = native_max_ev_coexistence(maximum)
                valid_amps = (type(current) is int and type(target) is int
                              and 0 <= current <= 80 and 0 <= target <= 80)
                if not coexistence and (evidence.get("rate_reduction") is not True
                        or record.get("operation") != "rate"
                        or not valid_amps or target > current):
                    return None
                if coexistence and record.get("operation") not in ("start", "rate"):
                    return None
                record["native_max_token"] = maximum["token"]
                record["native_max_direction"] = direction
                record["native_max_ev_coexistence"] = coexistence
            site_enforced = self.site_armed(record["site"]) or bool(
                maximum and native_max_ev_coexistence(maximum))
            old = self.managed.get(vin)
            record["attempt_id"] = uuid4().hex
            record["identities"] = sorted({record["identity"], *(old.get("identities", [old["identity"]]) if old else [])})
            if old and old.get("entry_id") != record.get("entry_id"):
                return None
            if any(key != vin and managed_devices(value) & managed_devices(record)
                   for key, value in self.managed.items()):
                return None
            if old and old["identity"] != record["identity"]:
                # A provider fallback must not erase an uncertain earlier
                # demand. Keep its larger power envelope for the same VIN.
                record["reserved_w"] = max(record["reserved_w"], old["reserved_w"])
            if old:
                record["reserved_w"] = max(record["reserved_w"], old["reserved_w"])
            if site_enforced and not evidence.get("rate_reduction"):
                now = self.clock()

                def finite(value):
                    return (isinstance(value, (int, float)) and not isinstance(value, bool)
                            and math.isfinite(value))

                numbers = [evidence.get(k) for k in ("grid_w", "battery_pending_w", "meter_at")]
                cap = evidence.get("cap_w")
                # +inf is an explicit no-limit site (gateway and PowerSync unset).
                if (not all(finite(n) for n in numbers)
                        or not isinstance(cap, (int, float)) or isinstance(cap, bool)
                        or not (math.isfinite(cap) or cap == math.inf)
                        or not 0 <= now-evidence["meter_at"] <= 15
                        or evidence["cap_w"] < 0):
                    return None
                # The car's own draw may only offset its reservation when it
                # was read with the meter. A Tesla BLE bridge reports every
                # 10-20 s, so its reading is rarely within 5 s of the 2 s
                # meter: count the whole reservation on top of the metered
                # grid instead of refusing. That overstates demand, never
                # understates it (live 2026-12-05: a Boost was refused with
                # about 11 kW of import headroom spare).
                vehicle_at, actual_ev = evidence.get("vehicle_at"), evidence.get("actual_ev_w")
                ev_offset = (actual_ev if finite(vehicle_at) and finite(actual_ev)
                             and 0 <= now-vehicle_at <= 15
                             and abs(vehicle_at-evidence["meter_at"]) <= 5 else 0.0)
                prospective = (evidence["grid_w"] + self.unobserved_w(record["site"], exclude_vin=vin)
                    + max(0.0, record["reserved_w"]-ev_offset)
                    + max(0.0, evidence["battery_pending_w"]))
                native_flexible = evidence.get("native_flexible_battery_w", 0.0)
                if (not isinstance(native_flexible, (int, float)) or isinstance(native_flexible, bool)
                        or not math.isfinite(native_flexible) or native_flexible < 0
                        or (native_flexible and (not isinstance(evidence.get("native_battery_proof"), tuple)
                            or not evidence["native_battery_proof"]
                            or not isinstance(evidence.get("actual_battery_charge_w"), (int, float))
                            or isinstance(evidence["actual_battery_charge_w"], bool)
                            or not math.isfinite(evidence["actual_battery_charge_w"])
                            or native_flexible > evidence["actual_battery_charge_w"]))):
                    return None
                borrowed = max(0.0, prospective-native_flexible-evidence["cap_w"])
                lendable = evidence.get("borrowable_battery_w", 0)
                if (borrowed and (evidence.get("battery_generation") is None
                        or not isinstance(lendable, (int, float)) or isinstance(lendable, bool)
                        or not math.isfinite(lendable) or borrowed > max(0.0, lendable))):
                    return None
            managed = deepcopy(self.managed)
            managed[vin] = record
            await self.store.async_save({"entries": self.entries, "managed": managed})
            self.managed = managed
            self.managed_settle.pop(vin, None)
            self.managed_local_settle.pop(vin, None)
            self.revision += 1
            return {"revision": self.revision, "vin": vin, "record": deepcopy(record),
                    "previous": deepcopy(old), "previous_task": self.managed_tasks.get(vin),
                    "battery_generation": evidence.get("battery_generation") if
                        site_enforced and not evidence.get("rate_reduction") else None}

    async def adopt_orphaned_managed(self, vin, record, entry_id, is_orphaned):
        """Rebind demand left by a removed entry without changing its envelope.

        Only the owner key changes. The reservation, uncertainty and history
        stay intact until the normal fresh-stop proof settles it.
        """
        task = asyncio.create_task(self._adopt_orphaned_managed(vin, record, entry_id, is_orphaned))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        return await asyncio.shield(task)

    async def _adopt_orphaned_managed(self, vin, record, entry_id, is_orphaned):
        async with self.lock:
            current = self.managed.get(vin)
            task = self.managed_tasks.get(vin)
            if (current is not record or not isinstance(entry_id, str) or not entry_id
                    or current.get("entry_id") == entry_id
                    or (task is not None and not task.done()) or is_orphaned() is not True):
                return None
            managed = deepcopy(self.managed)
            managed[vin] = {**deepcopy(current), "entry_id": entry_id,
                            "adopted_from_entry_id": current.get("entry_id")}
            await self.store.async_save({"entries": self.entries, "managed": managed})
            if self.managed.get(vin) is not record:
                await self.store.async_save({"entries": self.entries, "managed": self.managed})
                return None
            self.managed = managed
            self.managed_settle.pop(vin, None)
            self.managed_local_settle.pop(vin, None)
            self.revision += 1
            return managed[vin]

    async def abort_managed(self, ticket):
        """Roll back a proven unsent attempt without erasing an older command."""
        task = asyncio.create_task(self._abort_managed(ticket))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        await asyncio.shield(task)

    async def _abort_managed(self, ticket):
        async with self.lock:
            vin = ticket["vin"]
            current = self.managed.get(vin)
            if current is None or current.get("attempt_id") != ticket["record"].get("attempt_id"):
                return
            managed = deepcopy(self.managed)
            if ticket["previous"] is None:
                managed.pop(vin)
            else:
                managed[vin] = deepcopy(ticket["previous"])
            await self.store.async_save({"entries": self.entries, "managed": managed})
            self.managed = managed
            self.managed_settle.pop(vin, None)
            self.managed_local_settle.pop(vin, None)
            self.managed_tasks.pop(vin, None)
            if ticket.get("previous_task") is not None:
                self.managed_tasks[vin] = ticket["previous_task"]
            self.revision += 1

    async def reconcile_managed(self, vin, sample, *, is_current=None):
        """Narrow/release only after the provider task and two settled reports."""
        task = asyncio.create_task(self._reconcile_managed(vin, deepcopy(sample), is_current=is_current))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        await asyncio.shield(task)

    async def _reconcile_managed(self, vin, sample, *, is_current=None):
        async with self.lock:
            record = self.managed.get(vin)
            task = self.managed_tasks.get(vin)
            if record is None or (task is not None and not task.done()):
                return
            if is_current is not None and is_current() is not True:
                return
            now = self.clock()
            stamps = [sample.get(k) for k in ("vehicle_at", "meter_at", "setting_at")]
            if (sample.get("identity") != record["identity"]
                    or not all(isinstance(at, (int, float)) and 0 <= now-at <= 15 for at in stamps)
                    or max(stamps)-min(stamps) > 5
                    or min(stamps) <= record.get("submitted_at", 0)
                    or not isinstance(sample.get("amps"), (int, float))
                    or not 0 <= sample["amps"] <= 80
                    or not isinstance(sample.get("actual_w"), (int, float))
                    or not math.isfinite(sample["actual_w"])):
                ages = ", ".join(
                    f"{name}={now-at:.0f}s" if isinstance(at, (int, float)) else f"{name}=missing"
                    for name, at in zip(("vehicle", "powerwall", "setting"), stamps))
                _LOGGER.debug(
                    "EV headroom reservation kept for %s: readings not fresh and aligned "
                    "(need each <=15s old and within 5s of each other; %s)",
                    vin_label(vin), ages)
                return
            self.observe(vin, watts=sample["actual_w"], at=sample["vehicle_at"], meter_at=sample["meter_at"])
            state = (sample["amps"], sample.get("charging"), sample.get("owner_active"),
                     sample.get("source_identity"))
            first = self.managed_settle.get(vin)
            if first is None or first[1] != state:
                self.managed_settle[vin] = (min(stamps), state)
                return
            if min(stamps)-first[0] < 3:
                return
            managed = deepcopy(self.managed)
            released = False
            if (not sample.get("owner_active") and
                    (sample.get("charging") is False or sample["amps"] != record.get("target_amps"))):
                managed.pop(vin)
                released = True
            elif (sample["amps"] == record.get("target_amps")
                    and sample["actual_w"] <= record.get("target_w", 0)+250):
                managed[vin]["reserved_w"] = record["target_w"]
                managed[vin]["uncertain"] = False
            else:
                _LOGGER.debug(
                    "EV headroom reservation kept for %s: car draw %.0f W at %s A does not "
                    "match the confirmed setting", vin_label(vin), sample["actual_w"], sample["amps"])
                return
            if managed == self.managed:
                if sample.get("owner_active"):
                    _LOGGER.debug(
                        "EV headroom reservation kept for %s: a charging owner still holds "
                        "the loadpoint", vin_label(vin))
                return
            if self.managed.get(vin) is not record or (is_current is not None and is_current() is not True):
                return
            await self.store.async_save({"entries": self.entries, "managed": managed})
            if self.managed.get(vin) is not record or (is_current is not None and is_current() is not True):
                # The save may have yielded to a runtime/provider replacement.
                # Keep the current map, including every other VIN, and restore
                # that conservative projection durably before releasing lock.
                await self.store.async_save({"entries": self.entries, "managed": self.managed})
                return
            self.managed = managed
            self.revision += 1
            if released:
                _LOGGER.info(
                    "EV headroom reservation released for %s: fresh vehicle and Powerwall "
                    "readings confirm the car stopped", vin_label(vin))

    async def release_managed_local_stop(self, vin, sample, *, is_current=None):
        """Retire demand after two fresh local receipts show the car is not charging."""
        task = asyncio.create_task(self._release_managed_local_stop(
            vin, deepcopy(sample), is_current=is_current))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        return await asyncio.shield(task)

    async def _release_managed_local_stop(self, vin, sample, *, is_current=None):
        async with self.lock:
            record = self.managed.get(vin)
            task = self.managed_tasks.get(vin)
            if record is None or (task is not None and not task.done()):
                return False
            if is_current is not None and is_current() is not True:
                return False
            now = self.clock()
            at = sample.get("vehicle_at")
            if (sample.get("identity") != record["identity"]
                    or not isinstance(at, (int, float)) or isinstance(at, bool)
                    or not math.isfinite(at) or at > now
                    or at <= record.get("submitted_at", 0)
                    or sample.get("amps") != 0 or sample.get("charging") is not False
                    or sample.get("owner_active") is not False):
                self.managed_local_settle.pop(vin, None)
                return False
            if now-at > 15:
                # Only a fresh receipt counts, but ageing does not undo it. A
                # bridge polls an idle car minutes apart, so the first receipt
                # must survive until the second arrives.
                return False
            # A stopped or unplugged car draws nothing, so no meter alignment
            # is needed. Two distinct receipts of the same stop guard against
            # a single transient report.
            key = (sample.get("source"), sample.get("state"))
            first = self.managed_local_settle.get(vin)
            if (first is None or first[1] != key
                    or not 0 <= at-first[0] <= LOCAL_STOP_PAIR_SECONDS
                    or first[0] <= record.get("submitted_at", 0)):
                self.managed_local_settle[vin] = (at, key)
                return False
            if at-first[0] < 3:
                return False
            managed = deepcopy(self.managed)
            managed.pop(vin)
            await self.store.async_save({"entries": self.entries, "managed": managed})
            if self.managed.get(vin) is not record or (is_current is not None and is_current() is not True):
                await self.store.async_save({"entries": self.entries, "managed": self.managed})
                return False
            self.managed = managed
            self.managed_settle.pop(vin, None)
            self.managed_local_settle.pop(vin, None)
            self.revision += 1
            _LOGGER.info(
                "EV headroom reservation released for %s: fresh Tesla BLE readings confirm "
                "the car %s", vin_label(vin),
                {"disconnected": "is unplugged", "asleep": "is asleep"}.get(
                    sample.get("state"), "stopped"))
            return True


    async def release_managed_away(self, vin, *, location, is_current=None):
        """Retire demand for a car that is away from this site's meter.

        An away car cannot draw from this site, whatever happened to its last
        command, so neither its owner, its command-recovery history nor a
        missing local reading should keep reserving site headroom (live
        2026-11-30: an away car held 7.6 kW for 18 hours). The away reading
        must persist for ``AWAY_SETTLE_SECONDS`` before the reservation goes.
        """
        task = asyncio.create_task(self._release_managed_away(
            vin, location, is_current=is_current))
        self.storage_tasks.add(task)
        task.add_done_callback(self.storage_tasks.discard)
        return await asyncio.shield(task)

    async def _release_managed_away(self, vin, location, *, is_current=None):
        async with self.lock:
            record = self.managed.get(vin)
            task = self.managed_tasks.get(vin)
            if record is None or (task is not None and not task.done()):
                self.managed_away_settle.pop(vin, None)
                return False
            if is_current is not None and is_current() is not True:
                return False
            now = self.clock()
            first = self.managed_away_settle.get(vin)
            if first is None or first[1] != record.get("attempt_id") or now < first[0]:
                self.managed_away_settle[vin] = (now, record.get("attempt_id"))
                return False
            if now-first[0] < AWAY_SETTLE_SECONDS:
                return False
            managed = deepcopy(self.managed)
            managed.pop(vin)
            await self.store.async_save({"entries": self.entries, "managed": managed})
            if self.managed.get(vin) is not record or (is_current is not None and is_current() is not True):
                await self.store.async_save({"entries": self.entries, "managed": self.managed})
                return False
            self.managed = managed
            self.managed_settle.pop(vin, None)
            self.managed_local_settle.pop(vin, None)
            self.managed_away_settle.pop(vin, None)
            self.revision += 1
            _LOGGER.info(
                "EV headroom reservation released for %s: the car is away (%s), so it "
                "cannot draw from this site", vin_label(vin), location)
            return True

    def clear_managed_away(self, vin):
        """Forget a pending away observation once the car is seen at home."""
        self.managed_away_settle.pop(vin, None)


class EntryRateJournal:
    def __init__(self, budget, entry_id, site):
        self.budget, self.entry_id, self.site = budget, entry_id, site

    async def async_load(self):
        await self.budget.load()
        await self.budget.drain_storage()
        async with self.budget.lock:
            return deepcopy(self.budget.entries.get(self.entry_id, {}))

    async def async_save(self, data):
        await self.budget.save_entry(self.entry_id, self.site, data)


async def budget_for(hass):
    from homeassistant.helpers.storage import Store
    if RUNTIME_KEY not in hass.data:
        hass.data[RUNTIME_KEY] = SharedRateBudget(Store(hass, 1, "power_sync.tesla_native_rate_budget"))
    budget = hass.data[RUNTIME_KEY]
    await budget.load()
    return budget
