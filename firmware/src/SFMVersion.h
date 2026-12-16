#pragma once

#include <stdint.h>

namespace sfm {

// Bump together with firmware/library.properties. major.minor is the board
// revision (board v1.1 is 1.1.x). Every release bumps the patch, and the
// changelog says whether the wire format changed. Record that under
// Versioning in firmware/docs/HARDCODED_VALUES.md.
// 1.1.0: v1.1 board. AEI is GPIO16. GPIO14 is the touch shield, held LOW.
// 1.0.2 renames 1.7.2 for the v1.0 board. Legacy 1.6.x and 1.7.x stay in old logs.
constexpr uint8_t kFirmwareVersionMajor = 1;
constexpr uint8_t kFirmwareVersionMinor = 1;
constexpr uint8_t kFirmwareVersionPatch = 0;
constexpr char    kFirmwareVersionStr[] = "1.1.0";

} // namespace sfm
