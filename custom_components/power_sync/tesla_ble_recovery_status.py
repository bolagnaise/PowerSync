"""Read-only BLE capabilities and retained-history recovery requirements.

Historical uncertainty and current admission blockers are reported separately.
This endpoint never refreshes, restarts, unlocks or reconciles a producer.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any


_EV_PROVIDERS = ("fleet_api", "tesla_ble", "teslemetry_bt", "both")


def _binding_blockers(hass: Any, entry: Any, runtime: dict, ref: dict, record: Any) -> tuple[list[str], str | None]:
    """Name each saved-binding check that would refuse this record's recovery.

    Explains the recovery action's own guards without relaxing any of them.
    The second value is the EV provider setting that was active when the
    record was saved, when changing only that setting explains the mismatch.
    """
    from . import tesla_ev_recovery as manager

    if not isinstance(record, dict) or not record:
        return ["attempt_record_missing"], None
    route = record.get("route")
    if not isinstance(route, dict) or route.get("kind") != "ble":
        return ["not_a_bridge_command"], None
    blockers = []
    if record.get("operation") not in {"start", "stop", "rate", "limit"}:
        blockers.append("unsupported_operation")
    if manager._record_compatible(hass, entry, runtime, ref["vehicle_id"], record):
        charger = manager._identity(hass, f"switch.{route.get('prefix')}_charger")
        if charger is None:
            blockers.append("charger_entity_missing_or_disabled")
        elif not manager._liability_matches_stock_scope(ref, charger):
            blockers.append("quarantine_bridge_changed")
        return blockers, None
    saved = route.get("entity_identity")
    saved = saved if isinstance(saved, dict) else {}
    current = manager._identity(hass, str(route.get("entity_id") or ""))
    if current is None:
        blockers.append("entity_renamed" if manager._renamed_entity(hass, saved)
                        else "entity_missing_or_disabled")
    else:
        blockers.extend(code for field, code in (
            ("platform", "entity_platform_changed"), ("config_entry_id", "esphome_entry_changed"),
            ("device_id", "device_changed"), ("unique_id", "entity_unique_id_changed"),
        ) if current.get(field) != saved.get(field))
    if route.get("vehicle_id") not in (None, ref["vehicle_id"]):
        blockers.append("vehicle_changed")
    saved_provider = None
    if route.get("pairing_digest") != manager._pairing_digest(entry, route, identity=saved):
        blockers.append("pairing_settings_changed")
        for provider in _EV_PROVIDERS:
            probe = SimpleNamespace(entry_id=entry.entry_id, data=entry.data,
                                    options={**entry.options, "ev_provider": provider})
            if route.get("pairing_digest") == manager._pairing_digest(probe, route, identity=saved):
                saved_provider = provider
                break
    return blockers or ["saved_route_changed"], saved_provider


def ble_recovery_status(hass: Any, entry: Any) -> dict[str, Any]:
    from .tesla_ble import (
        get_tesla_ble_charge_power_state, get_tesla_ble_companion_state, get_tesla_ble_observed_at,
    )
    from .tesla_ble_mapping import resolve_ble_prefixes
    from .tesla_ble_stop_recovery import (
        HELD_PHASES, StopRecoveryRefused, _live_refs, _retained_root, decode_proof,
    )

    runtime = hass.data.get("power_sync", {}).get(entry.entry_id, {})
    try:
        root = _retained_root(runtime)
        refs = _live_refs(runtime)
    except (StopRecoveryRefused, KeyError, TypeError, ValueError):
        return {"success": False, "error": "invalid_retained_history", "controls_issued": False}
    rows = []
    for ref in refs:
        record = root.get("vehicles", {}).get(ref["vehicle_id"], {}).get("attempts", {}).get(ref.get("attempt_id"), {})
        operation = record.get("operation", "unknown")
        route = record.get("route") or {}
        blockers, saved_provider = _binding_blockers(hass, entry, runtime, ref, record)
        rows.append({
            "vehicle_id": ref["vehicle_id"], "attempt_id": ref.get("attempt_id"),
            "hazard_id": ref.get("hazard_id"), "operation": operation,
            "transport": route.get("kind", ref.get("kind", "unknown")),
            "binding_blockers": blockers,
            **({"saved_ev_provider": saved_provider} if saved_provider else {}),
        })
    operations = sorted({row["operation"] if isinstance(row["operation"], str) else "unknown" for row in rows})
    # This is a candidate pathway only. The operator action still validates
    # complete history, exact identities, all producers and fresh native proof.
    stop_only = bool(rows) and all(row["operation"] == "stop" and row["transport"] == "ble" for row in rows)
    # Every Stop was saved before this board's ESPHome entry was replaced, as
    # re-flashing does. Normal Stop recovery would refuse it.
    blockers = {code for row in rows for code in row["binding_blockers"]}
    reflashed = (stop_only and "esphome_entry_changed" in blockers
                 and blockers <= {"esphome_entry_changed", "pairing_settings_changed"})
    config = {**entry.data, **entry.options}
    bridges = []
    for prefix in resolve_ble_prefixes(hass, config):
        power = get_tesla_ble_charge_power_state(hass, prefix)
        observed = get_tesla_ble_observed_at(hass, power)
        age = (datetime.now(timezone.utc) - observed).total_seconds() if observed else None
        entity_id = getattr(power, "entity_id", "")
        proof_state = hass.states.get(f"sensor.{prefix}_powersync_recovery_proof")
        protocol = None
        bridge_held = None
        if proof_state is not None:
            try:
                proof = decode_proof(proof_state.state)
                protocol, bridge_held = proof["v"], proof["m"] in HELD_PHASES
            except StopRecoveryRefused:
                pass
        bridges.append({
            "prefix": prefix,
            "power_receipt": (
                "paired_native_value" if get_tesla_ble_companion_state(hass, entity_id, "_sample") is not None
                else "native_timestamp" if get_tesla_ble_companion_state(hass, entity_id, "_received") is not None
                else "legacy_ha_timestamp"
            ),
            "power_sample_age_seconds": round(age, 1) if age is not None else None,
            "power_sample_fresh": age is not None and 0 <= age <= 90,
            "stop_recovery_protocol": protocol,
            "bridge_held": bridge_held,
        })
    sidecar = runtime.get("_tesla_ev_recovery_sidecar", {})
    pending = [item for item in sidecar.get("incidents", {}).values()
               if isinstance(item, dict) and item.get("activation_pending") is True]
    pending_service = ("power_sync.recover_ble_command_history"
                       if any((item.get("scope_basis") or {}).get("kind") == "ble_command_inventory_v2"
                              for item in pending) else "power_sync.recover_ble_stop_history")
    historical = [
        {"vehicle_id": vid, "attempt_id": aid, "operation": row.get("operation"),
         "outcome": row.get("outcome"), "operationally_reconciled": bool(row.get("recovery_retired"))}
        for vid, ledger in root.get("vehicles", {}).items()
        for aid, row in ledger.get("attempts", {}).items()
        if row.get("outcome") in {"pending", "sent_unknown"}
    ]
    charging_history = bool(rows) and all(row["operation"] in {"start", "stop", "rate", "limit"}
                                        and row["transport"] == "ble" for row in rows)
    # ``required`` describes command history; a bridge can also hold without any.
    held_only = not rows and any(b["bridge_held"] for b in bridges)
    return {
        "success": True, "controls_issued": False, "bridges": bridges,
        "retained_history": rows, "historical_unknown_attempts": historical,
        "recovery": {
            "required": bool(rows or pending), "operations": operations,
            "pending_commit_incidents": [item["incident_id"] for item in pending],
            # Why recovery would answer ``non_stop_or_unproven_history``.
            "binding_blockers": sorted(blockers),
            "candidate_service": (pending_service if pending else
                                  "power_sync.recover_readded_ble_stop" if reflashed else
                                  "power_sync.recover_ble_stop_history" if stop_only else
                                  "power_sync.recover_ble_command_history" if charging_history or held_only else None),
            **({"candidate_step": "recover_reflashed"} if reflashed and not pending else {}),
            "general_ble_recovery_available": bool(bridges)
                and all(b["stop_recovery_protocol"] == 2 for b in bridges),
            "reason": (
                "bridge_commit_pending" if pending else
                "complete_inventory_and_native_stop_proof_required" if charging_history
                else "unsupported_or_ambiguous_history" if rows
                else "bridge_held_without_history" if held_only else "no_retained_history"
            ),
        },
    }
