// SPDX-License-Identifier: AGPL-3.0-only
// PowerSync: a vehicle action the car explicitly refused (CarServer ERROR with
// a reason) is a definitive outcome. Retrying it cannot succeed, and timing
// out hides the refusal from Home Assistant. This header formats the refusal
// published on the optional "PowerSync Command Result" text sensor.
//
// Wire format v1 (one line, at most ~120 characters):
//   1;<seq>;<command>;<param>;refused;<reason>
// <seq> changes on every publish so Home Assistant never suppresses a repeat.
// <param> is the integer action parameter (setChargingSwitch: 1 = Start,
// 0 = Stop), or "?" when it is not known. <reason> is the car's plain-text
// reason, or "reason_<tag>" for a non-text reason.
#pragma once
#include <cstdint>
#include <cstring>
#include <string>

namespace esphome { namespace tesla_ble_vehicle { namespace command_result {

static constexpr size_t MAX_REASON_LENGTH = 64;

// The car reports these when the charging switch already has the requested
// state; the existing firmware treats them as the command completing.
inline bool is_charging_status_reason(const char *text) {
  return text != nullptr
      && (std::strcmp(text, "is_charging") == 0 || std::strcmp(text, "is_not_charging") == 0);
}

inline std::string refusal_reason(bool plain_text, const char *text, unsigned tag) {
  if (!plain_text) return "reason_" + std::to_string(tag);
  std::string out;
  if (text != nullptr) {
    for (const char *c = text; *c != '\0' && out.size() < MAX_REASON_LENGTH; ++c) {
      const unsigned char ch = static_cast<unsigned char>(*c);
      out.push_back((ch < 0x20 || ch >= 0x7f || ch == ';') ? '_' : static_cast<char>(ch));
    }
  }
  return out.empty() ? std::string("unspecified") : out;
}

inline std::string format_refusal(uint32_t seq, const std::string &command,
                                  bool param_known, int32_t param, const std::string &reason) {
  return "1;" + std::to_string(seq) + ";" + command + ";"
      + (param_known ? std::to_string(param) : std::string("?")) + ";refused;" + reason;
}

}}}  // namespace esphome::tesla_ble_vehicle::command_result
