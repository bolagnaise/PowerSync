"""A car's explicit refusal of a BLE vehicle action is a definitive outcome.

Ticket #150 follow-up: the car answered Start with CarServer ERROR and the
plain-text reason "requested" (already requesting charge while the charger
supplied no power). The bridge only handled "is_charging"/"is_not_charging",
so the reply fell through, the command timed out five times and Home
Assistant recorded an unconfirmed Start with a retained recovery hold.

These tests compile the production response-handling block with mocked
protobuf types, and check that the firmware's report parses on the HA side.
"""
from pathlib import Path
import importlib.util
import subprocess
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "esphome/components/tesla_ble_vehicle"


def _extract(production: str, start_marker: str, end_marker: str, *, after: str = "") -> str:
    base = production.index(after) if after else 0
    start = production.index(start_marker, base)
    end = production.index(end_marker, start)
    return production[start:end]


@pytest.fixture(scope="module")
def refusal_binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("ble_command_refusal")
    production = (COMPONENT / "tesla_ble_vehicle.cpp").read_text()
    response = _extract(
        production,
        "          if (static_carserver_response_.has_actionStatus && !command_queue_.empty())",
        "          break;\n        }\n        default:",
        after="case UniversalMessage_Domain_DOMAIN_INFOTAINMENT:",
    )
    (out / "actual_action_status.inc").write_text(response)
    publish = _extract(
        production,
        "    {\n",
        "\n    void TeslaBLEVehicle::loop()",
        after="void TeslaBLEVehicle::publish_command_refusal(",
    )
    (out / "actual_publish_refusal.inc").write_text(publish)
    source = out / "refusal.cpp"
    source.write_text(r'''
#include "command_result.h"
#include <cstdio>
#include <cstring>
#include <iostream>
#include <queue>
#include <stdexcept>
#include <string>
using namespace esphome::tesla_ble_vehicle;
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
constexpr int UniversalMessage_Domain_DOMAIN_VEHICLE_SECURITY=1;
constexpr int UniversalMessage_Domain_DOMAIN_INFOTAINMENT=2;
constexpr int CarServer_OperationStatus_E_OPERATIONSTATUS_OK=0;
constexpr int CarServer_OperationStatus_E_OPERATIONSTATUS_ERROR=1;
constexpr unsigned CarServer_ResultReason_plain_text_tag=1;
enum class AllowedMsg { GetVehicleDataMessage, VehicleActionMessage };
enum class BLE_CarServer_VehicleAction { DO_NOTHING, GET_CHARGE_STATE, SET_CHARGING_SWITCH, SET_CHARGING_AMPS };
enum class BLECommandState { IDLE, READY, WAITING_FOR_RESPONSE, WAITING_FOR_GET_POST_SET };
struct ActionDetail { AllowedMsg whichMsg; };
struct BLECommand {
 int domain=UniversalMessage_Domain_DOMAIN_INFOTAINMENT;
 std::string execute_name="setChargingSwitch";
 BLE_CarServer_VehicleAction action=BLE_CarServer_VehicleAction::SET_CHARGING_SWITCH;
 BLECommandState state=BLECommandState::WAITING_FOR_RESPONSE;
};
struct Reason { unsigned which_reason{0}; struct { char plain_text[64]{}; } reason; };
struct ActionStatus { int result{0}; bool has_result_reason{false}; Reason result_reason; };
struct Response { bool has_actionStatus{true}; ActionStatus actionStatus; };
struct TextSensor { std::string state; int publishes{0};
 void publish_state(const std::string &value) { state=value; ++publishes; } };
struct Recovery { bool reading() const { return false; } };
struct Fake {
 Response static_carserver_response_;
 std::queue<BLECommand> command_queue_;
 TextSensor sensor;
 TextSensor *command_result_{&sensor};
 uint32_t command_result_seq_{41};
 BLE_CarServer_VehicleAction inflight_action_{BLE_CarServer_VehicleAction::SET_CHARGING_SWITCH};
 int32_t inflight_param_{1};
 bool recovery_proof_{false};
 Recovery stop_recovery_;
 void read_stop_recovery_sample(const Response &) {}
 int handleInfoCarServerResponse(const Response &) { return 0; }
 ActionDetail get_action_detail(BLE_CarServer_VehicleAction action) {
  return {action==BLE_CarServer_VehicleAction::GET_CHARGE_STATE ? AllowedMsg::GetVehicleDataMessage : AllowedMsg::VehicleActionMessage};
 }
 void publish_command_refusal(const BLECommand &command, const std::string &reason)
#include "actual_publish_refusal.inc"
 void handle() {
#include "actual_action_status.inc"
 }
};
void require(bool value, const char *message) { if(!value) throw std::runtime_error(message); }
void error(Fake &f, bool has_reason, unsigned tag, const char *text) {
 f.static_carserver_response_.actionStatus.result=CarServer_OperationStatus_E_OPERATIONSTATUS_ERROR;
 f.static_carserver_response_.actionStatus.has_result_reason=has_reason;
 f.static_carserver_response_.actionStatus.result_reason.which_reason=tag;
 std::snprintf(f.static_carserver_response_.actionStatus.result_reason.reason.plain_text, 64, "%s", text);
}
int main(int argc, char **argv) {
 const std::string scenario=argc>1 ? argv[1] : "";
 try {
  Fake f;
  BLECommand command;
  if(scenario=="get_with_reason") { command.execute_name="getChargeState"; command.action=BLE_CarServer_VehicleAction::GET_CHARGE_STATE; }
  if(scenario=="not_waiting") command.state=BLECommandState::WAITING_FOR_GET_POST_SET;
  if(scenario=="stop_refused") f.inflight_param_=0;
  if(scenario=="param_unknown") f.inflight_action_=BLE_CarServer_VehicleAction::SET_CHARGING_AMPS;
  if(scenario=="no_sensor") f.command_result_=nullptr;
  f.command_queue_.push(command);
  if(scenario=="start_requested" || scenario=="stop_refused" || scenario=="param_unknown" || scenario=="no_sensor"
     || scenario=="get_with_reason" || scenario=="not_waiting") error(f, true, CarServer_ResultReason_plain_text_tag, "requested");
  else if(scenario=="is_charging") error(f, true, CarServer_ResultReason_plain_text_tag, "is_charging");
  else if(scenario=="is_not_charging") error(f, true, CarServer_ResultReason_plain_text_tag, "is_not_charging");
  else if(scenario=="empty_reason") error(f, true, CarServer_ResultReason_plain_text_tag, "");
  else if(scenario=="unsafe_reason") error(f, true, CarServer_ResultReason_plain_text_tag, "a;b\nc");
  else if(scenario=="non_text_reason") error(f, true, 7, "");
  else if(scenario=="no_reason") error(f, false, 0, "");
  else throw std::runtime_error("unknown scenario");
  f.handle();
  const bool popped=f.command_queue_.empty();
  if(scenario=="no_reason") {
   require(!popped && f.command_queue_.front().state==BLECommandState::READY, "an ERROR without a reason keeps the retry path");
   require(f.sensor.publishes==0, "an unexplained ERROR is not a refusal");
  } else if(scenario=="is_charging" || scenario=="is_not_charging") {
   require(popped, "charging status replies still complete the command");
   require(f.sensor.publishes==0, "a completed command is not a refusal");
  } else if(scenario=="get_with_reason" || scenario=="not_waiting") {
   require(!popped && f.command_queue_.front().state==command.state, "only an action awaiting its response is refused");
   require(f.sensor.publishes==0, "no refusal published");
  } else if(scenario=="no_sensor") {
   require(popped, "refusal stops retries even without the companion sensor");
  } else {
   require(popped, "BUG: a refused action stays queued and times out after 5 retries");
   require(f.sensor.publishes==1, "refusal published once");
   std::cout << f.sensor.state << "\n";
  }
  return 0;
 } catch(const std::exception &e) {
  std::cerr << scenario << ": FAIL: " << e.what() << "\n";
  return 1;
 }
}
''')
    binary = out / "refusal"
    subprocess.run(["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(COMPONENT),
        "-I", str(out), str(source), "-o", str(binary)], check=True, capture_output=True, text=True)
    return binary


def _run(binary, scenario):
    return subprocess.run([str(binary), scenario], check=True, capture_output=True, text=True).stdout.strip()


def _parser():
    """Load tesla_ble.parse_tesla_ble_command_result without Home Assistant."""
    package = sys.modules.get("power_sync")
    if package is not None and hasattr(package, "__path__"):
        from power_sync.tesla_ble import parse_tesla_ble_command_result

        return parse_tesla_ble_command_result
    base = ROOT / "custom_components/power_sync"
    name = "_ps_refusal_pkg"
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(base)]
    sys.modules[name] = pkg
    for module in ("const", "tesla_ble"):
        spec = importlib.util.spec_from_file_location(f"{name}.{module}", base / f"{module}.py")
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[f"{name}.{module}"] = loaded
        spec.loader.exec_module(loaded)
    return sys.modules[f"{name}.tesla_ble"].parse_tesla_ble_command_result


@pytest.mark.parametrize(("scenario", "expected"), [
    ("start_requested", "1;42;setChargingSwitch;1;refused;requested"),
    ("stop_refused", "1;42;setChargingSwitch;0;refused;requested"),
    ("param_unknown", "1;42;setChargingSwitch;?;refused;requested"),
    ("empty_reason", "1;42;setChargingSwitch;1;refused;unspecified"),
    ("unsafe_reason", "1;42;setChargingSwitch;1;refused;a_b_c"),
    ("non_text_reason", "1;42;setChargingSwitch;1;refused;reason_7"),
])
def test_car_refusal_ends_the_command_and_is_published(refusal_binary, scenario, expected):
    published = _run(refusal_binary, scenario)
    assert published == expected
    parsed = _parser()(published)
    assert parsed is not None
    assert parsed["command"] == "setChargingSwitch"
    assert parsed["reason"] == expected.rsplit(";", 1)[1]


@pytest.mark.parametrize("scenario", [
    "no_reason", "is_charging", "is_not_charging", "get_with_reason", "not_waiting", "no_sensor",
])
def test_existing_response_semantics_are_kept(refusal_binary, scenario):
    assert _run(refusal_binary, scenario) == ""


@pytest.mark.parametrize("value", [
    None, "", "unknown", "unavailable", "2;1;setChargingSwitch;1;refused;requested",
    "1;x;setChargingSwitch;1;refused;requested", "1;1;setChargingSwitch;1;accepted;ok",
    "1;1;;1;refused;requested", "1;1;setChargingSwitch;one;refused;requested",
    "1;1;setChargingSwitch;1;refused;", "1;1;setChargingSwitch;1;refused;" + "x" * 300,
])
def test_parser_rejects_anything_but_a_v1_refusal(value):
    assert _parser()(value) is None


def test_companion_package_and_component_wire_the_refusal_sensor():
    init = (COMPONENT / "__init__.py").read_text()
    assert 'cv.Optional("command_result")' in init
    assert "set_command_result" in init
    package = (ROOT / "esphome/stop-recovery.yaml").read_text()
    assert "id: powersync_command_result" in package
    assert 'name: "PowerSync Command Result"' in package
    assert "command_result: powersync_command_result" in package
    production = (COMPONENT / "tesla_ble_vehicle.cpp").read_text()
    # The parameter is recorded for the action actually written to the car.
    execute = _extract(production, "execute_cmd = [this, action, action_str, param, long_param]()",
                       "        };\n")
    assert execute.index("inflight_param_ = static_cast<int32_t>(param);") < execute.index("writeBLE(")
