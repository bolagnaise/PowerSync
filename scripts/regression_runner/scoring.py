"""Independent accounting and invariants. This code never selects a plan."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

from .trusted_contract import ContractError


def primitive(value):
    if type(value) is list:
        return [primitive(v) for v in value]
    if type(value) is dict:
        if "$datetime" in value:
            result = datetime.fromisoformat(value["$datetime"])
            return result.astimezone(ZoneInfo(value["zone"])) if value.get("zone") else result
        if "$tuple" in value:
            return [primitive(v) for v in value["$tuple"]]
        if "$class" in value:
            return primitive(value["fields"])
        return {k: primitive(v) for k, v in value.items()}
    return value


def score(bundle, schedule, *, terminal_price=0.0):
    """Common tariff cashflow, terminal energy and independent limit checks.

    Complex settlement/EV policy metrics are explicitly unsupported in v1,
    rather than borrowing the candidate's own objective or reporting a pass.
    """
    inputs, state = primitive(bundle["inputs"]), primitive(bundle["state"])
    dt = float(state["dt_hours"])
    capacity = float(state["capacity_kwh"])
    opening_soc = float(inputs["current_soc"])
    if not math.isfinite(terminal_price) or capacity <= 0 or dt <= 0:
        raise ContractError("unsupported_physical_inputs")
    rows = primitive(schedule)
    length = min(max(len(inputs[k]) for k in ("import_prices", "export_prices", "solar_forecast", "load_forecast")),
                 int(state["horizon_hours"] * 60 / state["interval_minutes"]))
    if len(rows) != length:
        raise ContractError("schedule_length_mismatch")
    def series(key, default):
        values = inputs.get(key) if key == "grid_only_slots" else inputs[key]
        if type(values) is bool or values is None:
            return [default if values is None else values] * length
        return list(values[:length]) + [default] * max(0, length - len(values))
    prices_in, prices_out = series("import_prices", 0.30), series("export_prices", 0.08)
    solar, load = series("solar_forecast", 0.0), series("load_forecast", 0.0)
    can_charge = series("grid_charge_allowed", True)
    valid = series("price_valid_slots", True)
    blocked = series("block_battery_charge", False)
    export_allowed = series("allow_battery_export", False)
    grid_only = series("grid_only_slots", False)
    caps = series("grid_export_limits_w", state["max_grid_export_w"])
    timestamps = inputs["schedule_timestamps"]
    manual_modes = (inputs["manual_control"] or {}).get("mode_slots") or []
    soc = opening_soc
    optimizer_reserve = state["backup_reserve"]
    grid_charge_cap = state["grid_charge_soc_cap"]
    hardware_reserve = (
        state["hardware_reserve"] if state["hardware_reserve_known"]
        else optimizer_reserve
    )
    natural_floor = min(opening_soc, hardware_reserve)
    import_cost = export_revenue = import_kwh = export_kwh = throughput = 0.0
    violations = []
    unsupported = []
    def active(value):
        if type(value) in (list, tuple):
            return any(active(item) for item in value)
        return value is not None and bool(value)

    if inputs["ev_plan"] is not None:
        unsupported.append("ev_policy_and_deadlines")
    if inputs["manual_control"] is not None:
        unsupported.append("manual_control")
    if inputs["cost_neutral_plan"] is not None or inputs["cost_neutral_earnings_cap"] is not None:
        unsupported.append("cost_neutral_settlement")
    if active(inputs["export_bonus_prices"]) or active(inputs["import_bonus_prices"]):
        unsupported.append("settlement_bonuses")
    if any(export_allowed) and any(active(value) for value in (
            inputs["export_reserve_floor"], state["export_reserve_floor"], state["export_reserve_floor_slots"])):
        unsupported.append("export_reserve_policy")
    if state["max_battery_export_w"] is not None and state["max_battery_export_w"] < state["max_discharge_w"] and any(export_allowed):
        unsupported.append("battery_export_limit_policy")
    complex_grid_charge = inputs["ev_plan"] is not None
    if grid_charge_cap < 0.999 and inputs["allow_grid_charge"] and complex_grid_charge:
        unsupported.append("grid_charge_soc_cap_policy")
    if inputs["priority_export_enabled"] or active(inputs["priority_export_slots"]):
        unsupported.append("priority_export_policy")
    if inputs["disable_idle"]:
        unsupported.append("disable_idle_policy")
    if any(active(inputs[name]) for name in ("cost_neutral_slots", "cost_neutral_forecast_import_cost", "cost_neutral_fixed_cost_allowance")):
        unsupported.append("cost_neutral_settlement")
    accounting_complete = True
    for index, row in enumerate(rows):
        charge, discharge, ev = (float(row[k]) / 1000 for k in ("battery_charge_w", "battery_discharge_w", "ev_charge_w"))
        reported = float(row["soc"]) if row["soc"] is not None else None
        if any(not math.isfinite(x) for x in (charge, discharge, ev)) or min(charge, discharge, ev) < -1e-6:
            violations.append({"slot": index, "rule": "invalid_power"})
            accounting_complete = False
            continue
        expected_time = (timestamps[index] if index < len(timestamps) else timestamps[0] + timedelta(hours=dt * index)) if timestamps else None
        if expected_time is not None and row["timestamp"] != expected_time:
            violations.append({"slot": index, "rule": "timestamp_alignment"})
        if index and (row["timestamp"] - rows[index - 1]["timestamp"]).total_seconds() != dt * 3600:
            violations.append({"slot": index, "rule": "slot_duration"})
        if charge * 1000 > state["max_charge_w"] + 1 or discharge * 1000 > state["max_discharge_w"] + 1:
            violations.append({"slot": index, "rule": "battery_power_limit"})
        mode = manual_modes[index] if index < len(manual_modes) else None
        if grid_only[index] and not mode and discharge * 1000 > 1:
            violations.append({"slot": index, "rule": "grid_only_discharge"})
        grid_charge_allowed = (
            inputs["allow_grid_charge"] and can_charge[index]
            and not blocked[index] and valid[index]
        )
        solar_surplus = max(0.0, solar[index] - load[index] - ev)
        if (
            row["action"] == "charge" and mode != "charge"
            and grid_charge_cap < 0.999 and not complex_grid_charge
        ):
            grid_energy_kwh = max(0.0, charge - solar_surplus) * dt * state["charge_efficiency"]
            grid_headroom_kwh = max(0.0, grid_charge_cap - soc) * capacity
            if grid_energy_kwh > grid_headroom_kwh + 0.0002 * capacity:
                violations.append({"slot": index, "rule": "grid_charge_soc_cap"})
        requested_import = load[index] + ev + charge - solar[index] - discharge
        free_charge_request = (
            row["action"] == "charge" and mode is None and discharge == 0
            and grid_charge_allowed and prices_in[index] <= 0.001
            and grid_charge_cap >= 0.999
            and row["battery_charge_w"] == row["power_w"]
        )
        native_solar_charge = (
            row["action"] == "self_consumption" and mode is None and discharge == 0
            and not blocked[index] and charge <= solar_surplus + 0.00005
        )
        # These modes can report requested or available power even when
        # storage stops accepting energy at capacity.
        if free_charge_request or native_solar_charge:
            room_kwh = max(0.0, (1.0 - soc) * capacity)
            charge = min(charge, room_kwh / (state["charge_efficiency"] * dt))
        soc += (charge * state["charge_efficiency"] - discharge / state["discharge_efficiency"]) * dt / capacity
        floor = natural_floor
        if discharge > 1e-6 and row["action"] in ("export", "discharge") and mode != "export":
            floor = max(floor, optimizer_reserve)
        if soc < floor - 0.0002 or soc > 1.0002:
            violations.append({"slot": index, "rule": "soc_limit"})
        if reported is not None and (not math.isfinite(reported) or abs(reported - soc) > 0.0002):
            violations.append({"slot": index, "rule": "soc_energy_balance"})
        net = load[index] + ev + charge - solar[index] - discharge
        importing, exporting = max(0.0, net), max(0.0, -net)
        if state["max_grid_import_w"] is not None and requested_import * 1000 > state["max_grid_import_w"] + 1:
            violations.append({"slot": index, "rule": "grid_import_limit"})
        if caps[index] is not None and exporting * 1000 > caps[index] + 1:
            # Solar curtailment isn't represented by ScheduleAction alone.
            unsupported.append("solar_curtailment")
            accounting_complete = False
        if row["action"] == "charge" and not grid_charge_allowed:
            violations.append({"slot": index, "rule": "forbidden_grid_charge"})
        if row["action"] in ("export", "discharge") and (not export_allowed[index] or not valid[index]):
            violations.append({"slot": index, "rule": "forbidden_battery_export"})
        import_cost += importing * dt * prices_in[index]
        export_revenue += exporting * dt * prices_out[index]
        import_kwh += importing * dt
        export_kwh += exporting * dt
        throughput += (charge + discharge) * dt
    terminal_delta = (soc - opening_soc) * capacity
    return {"scorer_version": 1, "currency": bundle["currency"], "violations": violations,
            "unsupported_metrics": sorted(set(unsupported)), "accounting_complete": accounting_complete,
            "import_cost": import_cost if accounting_complete else None,
            "export_revenue": export_revenue if accounting_complete else None,
            "tariff_net_cost": import_cost - export_revenue if accounting_complete else None,
            "import_kwh": import_kwh if accounting_complete else None, "export_kwh": export_kwh if accounting_complete else None, "throughput_kwh": throughput,
            "terminal_soc": soc, "terminal_energy_delta_kwh": terminal_delta,
            "terminal_price": terminal_price,
            "common_score": None if unsupported or not accounting_complete else import_cost - export_revenue - terminal_delta * terminal_price,
            "first_action": {"action": rows[0]["action"], "duration_seconds": dt * 3600} if rows else None,
            "mode": "identical_input", "counterfactual_daily_savings": None}
