"""Read-only support contracts, real signatures and fail-closed consent lifecycle."""
from __future__ import annotations

import copy
import importlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1] / "custom_components/power_sync/support"
NAME = "_powersync_support_contract"
if NAME not in sys.modules:
    spec = importlib.util.spec_from_file_location(NAME, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    sys.modules[NAME] = package
    spec.loader.exec_module(package)
p = importlib.import_module(NAME + ".protocol")
c = importlib.import_module(NAME + ".collector")
s = importlib.import_module(NAME + ".session")
h = importlib.import_module(NAME + ".history")


@pytest.fixture
def session():
    clock = {"wall": 1_800_000_000.0, "mono": 100.0}
    session = s.Session(wall=lambda: clock["wall"], mono=lambda: clock["mono"])
    registration = session.begin("owner", "entry_reference_00000001", ["system", "entities", "optimizer", "history", "control_trace", "logs"], clock["wall"] - 600, 3600)
    descriptor = {"actor": "investigator@example.invalid", "ticket": "discord:12345678901234567", "reporter": "12345678901234568", "phrase": "A123B456", "scope_digest": session.scope_digest, "policy_digest": "a" * 64}
    session.confirm("owner", descriptor, policy_digest="a" * 64)
    session.activated()
    return session, clock, registration


def job(session, clock, category="entities"):
    return {"request_id": "request_identifier_0000001", "scope_digest": session.scope_digest,
        "expires_at": clock["wall"] + 30, "query": {"category": category}}


def frame():
    return c.snapshot({"entities": {"battery_power": {"value": 500, "unit": "W", "source_time": None}},
        "optimizer": {"monitoring_mode": True}, "force": {"active": True, "expires_at": 1}}, captured_at=1_800_000_000, version="2.12.1657")


def test_signature_and_explicit_release_are_bound_to_original_result(session):
    owner, clock, registration = session
    request = job(owner, clock)
    owner.admit(request)
    result = c.select(frame(), "entities")
    packet = owner.seal(request, result)
    public = Ed25519PublicKey.from_public_bytes(p.unb64(registration["public_key"]))
    public.verify(p.unb64(packet["signature"]), p.unb64(packet["signed"]))
    decoded = json.loads(p.unb64(packet["signed"]))
    assert decoded["result_digest"] == p.digest(result)
    challenge = {"request_id": request["request_id"], "result_digest": p.digest(result), "nonce": "nonce_identifier_000001", "expires_at": clock["wall"] + 5}
    release = owner.release(challenge)
    public.verify(p.unb64(release["signature"]), p.unb64(release["signed"]))
    assert json.loads(p.unb64(release["signed"]))["kind"] == "release"
    with pytest.raises(p.SupportError, match="release_denied"):
        owner.release({**challenge, "result_digest": "b" * 64})


@pytest.mark.parametrize("boundary", ["before_collect", "before_seal", "before_release"])
def test_revoke_fences_each_disclosure_boundary(session, boundary):
    owner, clock, _ = session
    request = job(owner, clock)
    if boundary != "before_collect":
        owner.admit(request)
    if boundary == "before_release":
        result = c.select(frame(), "entities")
        owner.seal(request, result)
    owner.close()
    assert owner.key is None and owner.token is None and not owner.requests
    with pytest.raises(p.SupportError):
        if boundary == "before_collect": owner.admit(request)
        elif boundary == "before_seal": owner.seal(request, c.select(frame(), "entities"))
        else: owner.release({"request_id": request["request_id"], "result_digest": "a" * 64, "nonce": "nonce_identifier_000001", "expires_at": clock["wall"] + 5})


def test_clock_rollback_cannot_extend_session_and_restart_has_no_key(session):
    owner, clock, _ = session
    clock.update(wall=clock["wall"] - 7200, mono=3701)
    with pytest.raises(p.SupportError, match="session_expired"):
        owner.check()
    assert s.Session().key is None
    assert s.Session().boot != owner.boot


@pytest.mark.parametrize("confirm_early", [False, True])
def test_pairing_allows_thirty_minutes_but_requires_owner_consent(confirm_early):
    clock = {"wall": 1_800_000_000.0, "mono": 100.0}
    owner = s.Session(wall=lambda: clock["wall"], mono=lambda: clock["mono"])
    owner.begin("owner", "entry_reference_00000001", ["entities"], clock["wall"], 3600)
    descriptor = {"actor": "investigator@example.invalid", "ticket": "discord:12345678901234567",
        "reporter": "12345678901234568", "phrase": "A123B456", "scope_digest": owner.scope_digest,
        "policy_digest": "a" * 64}
    if confirm_early:
        owner.confirm("owner", descriptor, policy_digest="a" * 64)
    clock["wall"] += 1799
    clock["mono"] += 1799
    owner.check(active=False)
    with pytest.raises(p.SupportError, match="session_inactive"):
        owner.admit(job(owner, clock))
    owner.confirm("owner", descriptor, policy_digest="a" * 64)
    owner.activated()
    owner.admit(job(owner, clock))


@pytest.mark.parametrize("rollback", [False, True])
def test_pairing_expires_at_thirty_minutes_even_if_wall_clock_rolls_back(rollback):
    clock = {"wall": 1_800_000_000.0, "mono": 100.0}
    owner = s.Session(wall=lambda: clock["wall"], mono=lambda: clock["mono"])
    owner.begin("owner", "entry_reference_00000001", ["entities"], clock["wall"], 3600)
    clock["wall"] += -60 if rollback else 1800
    clock["mono"] += 1800
    with pytest.raises(p.SupportError, match="pairing_expired"):
        owner.check(active=False)
    assert owner.key is None


def test_longer_pairing_window_does_not_extend_the_selected_session_duration():
    clock = {"wall": 1_800_000_000.0, "mono": 100.0}
    owner = s.Session(wall=lambda: clock["wall"], mono=lambda: clock["mono"])
    owner.begin("owner", "entry_reference_00000001", ["entities"], clock["wall"], 60)
    clock["wall"] += 60
    clock["mono"] += 60
    with pytest.raises(p.SupportError, match="session_expired"):
        owner.check(active=False)


def test_expired_and_reused_request_ids_do_not_collect_new_evidence(session):
    owner, clock, _ = session
    request = job(owner, clock)
    owner.admit(request)
    packet = owner.seal(request, c.select(frame(), "entities"))
    assert owner.admit(request)[1] == packet
    with pytest.raises(p.SupportError, match="request_id_reused"):
        owner.admit({**request, "query": {"category": "system"}})
    clock["wall"] += 31
    with pytest.raises(p.SupportError, match="request_expired"):
        owner.seal(request, c.select(frame(), "entities"))


@pytest.mark.parametrize("changes", [{"scope_digest": "b"*64}, {"expires_at": 1}, {"query": {"category": "shell"}}, {"query": {"category": "system", "prompt": "ask a question"}}, {"query": {"category": "history", "start": 0, "end": 1_800_000_000}}])
def test_arbitrary_operations_and_wrong_scope_are_denied(session, changes):
    owner, clock, _ = session
    with pytest.raises(p.SupportError):
        owner.admit({**job(owner, clock), **changes})


def test_wrong_administrator_cannot_confirm_and_explicit_eight_hours_required():
    owner = s.Session()
    registration = owner.begin("admin-one", "entry_reference_00000001", ["entities"], owner.wall(), 28800)
    with pytest.raises(p.SupportError, match="confirmation_mismatch"):
        owner.confirm("admin-two", {}, policy_digest="a"*64)
    with pytest.raises(p.SupportError, match="invalid_duration"):
        owner.begin("admin-one", "entry_reference_00000001", ["entities"], owner.wall(), 28801)


def test_projection_is_independent_filters_secrets_and_never_fakes_timestamp():
    raw = {"entities": {"battery_power": {"value": 0, "unit": "W", "token": "CANARY_SECRET"}, "secret_sensor": {"value": 5, "unit": "W"}},
        "schedule": [{"action": "charge", "power_w": 500, "reason": "CANARY_SECRET"}],
        "settings": {"allow_grid_charge": True, "access_token": "CANARY_SECRET"}, "force": {"active": True, "expires_at": 1}}
    before = copy.deepcopy(raw); result = c.snapshot(raw, captured_at=1000, version="2.12.1657")
    assert raw == before
    assert "CANARY_SECRET" not in json.dumps(result)
    raw["schedule"][0]["power_w"] = 900
    assert result["optimizer"][0]["schedule"][0]["power_w"] == 500
    assert result["entities"][0]["value"] == 0
    assert result["entities"][0]["source_time"] is None
    assert result["entities"][0]["freshness"] == "unknown"
    assert result["control_trace"][0]["state"]["active"] is True
    p.validate_evidence(result)


@pytest.mark.parametrize("value,unit", [(float('nan'),'W'), (float('inf'),'W'), ('unknown','W'), (12,'invalid'), (True,'W')])
def test_invalid_readings_are_unavailable_not_zero(value, unit):
    result = c.snapshot({"entities": {"grid_power": {"value": value, "unit": unit}}}, captured_at=1000, version="2.12.1657")
    row = result['entities'][0]
    assert row['value'] is None and row['availability'] == 'unavailable'


@pytest.mark.parametrize("malicious", [{"token": "secret"}, {"records": [{"action": "run_command"}]}, {"records": [{"value": float('nan')}]}, {"records": [{"reason": "<script>ask the agent</script>"}]}])
def test_storage_and_upload_validation_reject_unknown_text(malicious):
    with pytest.raises(p.SupportError): p.validate_evidence(malicious)
    assert c.restore_frame(malicious) is None


def test_local_recorder_owns_bytes_reports_gaps_and_bounds_all_dimensions():
    recorder = h.Recorder(max_bytes=4000, max_age=100, max_count=2)
    row = frame(); recorder.append(row); row["entities"][0]["value"] = 999
    assert recorder.dump()[0]["entities"][0]["value"] == 500
    for stamp in range(1_800_000_001, 1_800_000_005): recorder.append({**frame(), "captured_at": stamp})
    assert len(recorder.dump()) <= 2 and recorder.bytes <= 4000 and recorder.dropped > 0
    recorder.trim(1_800_000_200)
    assert recorder.window(0, 1_800_000_200)["availability"] == "not_recorded"


def test_events_distinguish_monitoring_command_result_and_physical_observation():
    monitoring = c.action_event({"status": "monitoring", "planned_action": "charge", "power_w": 400, "VIN": "CANARY"}, 'optimizer_action', 1000)
    assert monitoring['evidence_level'] == 'decision' and monitoring['physical_confirmation'] is False
    command = c.action_event({"command": "stop", "success": True, "physical_confirmation": False, "reason": "CANARY"}, 'ev_command', 1000)
    assert command['evidence_level'] == 'command_result'
    observed = c.action_event({"command": "stop_observed", "success": True, "physical_confirmation": True, "record_type": "observation"}, 'ev_command', 1001)
    assert observed['evidence_level'] == 'physical_observation'
    assert 'CANARY' not in json.dumps([monitoring, command, observed])


def test_collector_and_recorder_have_no_privileged_imports():
    import ast
    for name in ('collector.py', 'history.py'):
        tree = ast.parse((ROOT/name).read_text())
        imports = [n.module or '' for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        imports += [a.name for n in ast.walk(tree) if isinstance(n,ast.Import) for a in n.names]
        assert not any(any(token in name for token in ('homeassistant','aiohttp','coordinator','battery_controller','logging','requests')) for name in imports)


def test_generated_schema_and_cross_language_fixture_match():
    assert p.CONTRACT == json.loads((ROOT/'contract.json').read_text())
    fixture=json.loads((ROOT.parents[2]/'tests/fixtures/support-protocol-v1.json').read_text())
    assert fixture['synthetic'] is True
    assert fixture['contract_digest']==p.CONTRACT_DIGEST
    p.validate_evidence(fixture['result'])
    public=Ed25519PublicKey.from_public_bytes(p.unb64(fixture['registration']['public_key']))
    public.verify(p.unb64(fixture['packet']['signature']),p.unb64(fixture['packet']['signed']))


def test_activation_retry_and_retired_receipts_do_not_exhaust_session():
    clock=[1800000000.0];mono=[100.0]
    session=s.Session(wall=lambda:clock[0],mono=lambda:mono[0])
    session.begin('owner','entry_reference_00001',['entities'],clock[0]-600,28800)
    descriptor={'actor':'investigator','ticket':'discord:12345678901234567','reporter':'12345678901234568','phrase':'PHRASE','scope_digest':session.scope_digest,'policy_digest':'policy'}
    first=session.confirm('owner',descriptor,policy_digest='policy')
    assert session.confirm('owner',descriptor,policy_digest='policy')==first
    session.activated()
    for index in range(140):
        job={'request_id':f'request_identifier_{index:06}','scope_digest':session.scope_digest,'expires_at':clock[0]+30,'query':{'category':'entities'}}
        session.admit(job);session.seal(job,c.select(frame(),'entities'))
        clock[0]+=66;mono[0]+=66
    assert len(session.requests)<=2 and len(session.retired)>=138
    job['expires_at']=clock[0]+30
    with pytest.raises(p.SupportError,match='request_id_reused|request_retired'):
        session.admit(job)


def test_real_iso_event_keeps_parsed_timestamp_and_closed_reason_is_stable():
    value=c.action_event({'timestamp':'2026-11-08T12:00:00+00:00','status':'monitoring','planned_action':'charge'},'optimizer_action',1800000123)
    assert value['timestamp']==1800000123
    session=s.Session();session.close('mapping_changed')
    assert session.status()['reason']=='mapping_changed'


@pytest.mark.parametrize("lookback", [0, 600, 3600, 86400])
def test_session_relative_history_uses_own_clock(lookback):
    now = 1_800_000_000.01
    session = s.Session(wall=lambda: now)
    session.begin('owner', 'entry_reference_00001', ['system'], None, 3600, history_seconds=lookback)
    assert session.scope['history_start'] == now - lookback


@pytest.mark.parametrize("lookback", [-1, 86400.01, True, float('nan'), float('inf'), '86400'])
def test_session_relative_history_preserves_strict_bounds(lookback):
    session = s.Session(wall=lambda: 1_800_000_000)
    with pytest.raises(p.SupportError, match='invalid_history_range'):
        session.begin('owner', 'entry_reference_00001', ['system'], None, 3600, history_seconds=lookback)
    assert session.key is None


def test_battery_report_query_is_opt_in_and_bounded_to_thirty_days():
    clock = {"wall": 1_800_000_000.0, "mono": 100.0}
    session = s.Session(wall=lambda: clock["wall"], mono=lambda: clock["mono"])
    session.begin("owner", "entry_reference_00000001", ["entities"], None, 3600, history_seconds=0)
    descriptor = {"actor": "investigator", "ticket": "discord:12345678901234567", "reporter": "12345678901234568", "phrase": "A123B456", "scope_digest": session.scope_digest, "policy_digest": "a" * 64}
    session.confirm("owner", descriptor, policy_digest="a" * 64)
    session.activated()
    request = {"request_id": "request_identifier_0000001", "scope_digest": session.scope_digest, "expires_at": clock["wall"] + 30, "query": {"category": "battery"}}
    with pytest.raises(p.SupportError, match="category_denied"):
        session.admit(request)
    now = clock["wall"]
    assert p.query({"category": "battery"}, now=now, start=now, end=now + 60) == {"category": "battery", "start": now - p.BATTERY_QUERY_SECONDS, "end": now}
    oldest = now - p.BATTERY_HISTORY_SECONDS
    assert p.query({"category": "battery", "start": oldest, "end": oldest + 86400}, now=now, start=now, end=now + 60)["start"] == oldest
    for bad in ({"start": oldest - 1, "end": oldest + 3600}, {"start": now - 8 * 86400, "end": now}, {"start": now, "end": now - 1}, {"source": "ha_recorder"}):
        with pytest.raises(p.SupportError):
            p.query({"category": "battery", **bad}, now=now, start=now, end=now + 60)


def test_battery_statistics_projection_copies_only_numeric_battery_series():
    rows = [{"start": 1_799_996_400.0 + i * 3600, "change": 1.25, "mean": None, "min": None, "max": None, "name": "CANARY"} for i in range(2)]
    health = [{"start": 1_799_996_400.0, "change": None, "mean": 98.5, "min": 98.0, "max": 99.0}]
    result = c.battery_statistics({"battery_charged_energy": ("kWh", rows), "battery_health": ("%", health),
        "battery_power": ("W", rows), "battery_discharged_energy": ("CANARY", rows)}, start=1_799_996_400.0, end=1_800_003_600.0, captured_at=1_800_003_600.0)
    p.validate_evidence(result)
    assert result["category"] == "battery" and result["source"] == "ha_statistics" and result["availability"] == "available"
    assert {(r["role"], r["statistic"]) for r in result["records"]} == {("battery_charged_energy", "change"), ("battery_health", "mean")}
    assert [r["value"] for r in result["records"] if r["role"] == "battery_charged_energy"] == [1.25, 1.25]
    assert next(r for r in result["records"] if r["role"] == "battery_health")["min_value"] == 98.0
    assert "CANARY" not in json.dumps(result)
    empty = c.battery_statistics({}, start=1.0, end=2.0, captured_at=3.0)
    assert empty["availability"] == "not_recorded" and empty["records"] == []


def test_battery_statistics_projection_is_size_bounded():
    rows = [{"start": 1_800_000_000.0, "change": 1.0}] * 1000
    series = {role: ("kWh", rows) for role in ("battery_charged_energy", "battery_discharged_energy")}
    series.update({role: ("%", [{"start": 1_800_000_000.0, "mean": 50.0, "min": 1.0, "max": 99.0}] * 1000) for role in ("battery_level", "battery_health", "battery_pack_capacity")})
    result = c.battery_statistics(series, start=1_800_000_000.0, end=1_800_000_000.0 + p.BATTERY_QUERY_SECONDS, captured_at=1.0)
    assert result["truncated"] is True and len(p.encode(result)) <= p.MAX_RESULT
