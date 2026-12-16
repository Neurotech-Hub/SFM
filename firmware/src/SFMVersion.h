#pragma once

#include <stdint.h>

namespace sfm {

// Bump together with firmware/library.properties. major.minor is the board
// revision (board v1.0 is 1.0.x). Patch is the firmware release on that
// board. Record what changed under Versioning in
// firmware/docs/HARDCODED_VALUES.md.
// 1.0.2 renames 1.7.2 for the v1.0 board: reload beam recheck, 60 s feed
// timeout. Same code. Legacy 1.6.x and 1.7.x numbers stay in old logs.
constexpr uint8_t kFirmwareVersionMajor = 1;
constexpr uint8_t kFirmwareVersionMinor = 0;
constexpr uint8_t kFirmwareVersionPatch = 2;
constexpr char    kFirmwareVersionStr[] = "1.0.2";

} // namespace sfm
