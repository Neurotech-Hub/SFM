#pragma once

#include <Arduino.h>

namespace sfm {

// Pin map for the SFM v1.1 board (firmware 1.1.x). Board v1.0 stays on
// firmware 1.0.2 (tag fw-1.0.2), where AEI is GPIO14 and there is no shield pin.

// ---------------------------------------------------------------------------
// CAN (TWAI)
// ---------------------------------------------------------------------------
constexpr uint8_t PIN_CAN_TX = 33; // CAN_Tx  -> TWAI TX
constexpr uint8_t PIN_CAN_RX = 13; // CAN_Rx  -> TWAI RX

// ---------------------------------------------------------------------------
// Daisy-chain addressing (AEO/AEI)
// ---------------------------------------------------------------------------
// AEI: Address Enable In  – driven HIGH by the upstream node's AEO (or base).
// AEO: Address Enable Out – driven HIGH by this node once identity is resolved,
//      enabling the next downstream node to participate in discovery.
// GPIO16 reaches RJ45 IN pin 4 through R33 (100 ohm) and a PESD5V0L5UY clamp.
// GPIO47 reaches RJ45 OUT pin 4 through R31 (100 ohm) and the same kind of clamp.
constexpr uint8_t PIN_AEI = 16; // CAN_IO_16  INPUT_PULLDOWN
constexpr uint8_t PIN_AEO = 47; // CAN_IO_47  OUTPUT (default LOW)

// Spare CAN-RJ45 GPIOs. Each leaves the module through a 100 ohm resistor
// and a PESD5V0L5UY clamp (R30 on GPIO12, R32 on GPIO26).
constexpr uint8_t PIN_AUX_CAN_A = 12; // CAN_IO_12
constexpr uint8_t PIN_AUX_CAN_B = 26; // CAN_IO_26

// Touch shield conductor on J3 pin 1, through R12 (0 ohm). GPIO14 is the only
// ESP32-S3 touch channel that can drive a shield. 1.1.0 holds this output LOW
// so a connected shield does not float. The shield driver itself is not on.
constexpr uint8_t PIN_TOUCH_SHIELD = 14;

// ---------------------------------------------------------------------------
// Motor 1 – Pellet feeder (28BYJ-48 via ULN2003)
// Wire colours: Orange / Yellow / Pink / Blue
// AccelStepper HALF4WIRE argument order: (A1, A3, A2, A4) = O, P, Y, B
// Energise sequence: Orange -> Pink -> Yellow -> Blue (verify on bench)
// ---------------------------------------------------------------------------
constexpr uint8_t PIN_M1_A1 = 35; // Orange
constexpr uint8_t PIN_M1_A2 = 36; // Yellow
constexpr uint8_t PIN_M1_A3 = 37; // Pink
constexpr uint8_t PIN_M1_A4 = 38; // Blue

// ---------------------------------------------------------------------------
// Motor 2 – Actuator / elevator (28BYJ-48 via ULN2003)
// Same wire colour convention as M1
// ---------------------------------------------------------------------------
constexpr uint8_t PIN_M2_A1 = 40; // Orange
constexpr uint8_t PIN_M2_A2 = 41; // Yellow
constexpr uint8_t PIN_M2_A3 = 42; // Pink
constexpr uint8_t PIN_M2_A4 = 43; // Blue

// ---------------------------------------------------------------------------
// Photogates
// Pellet / load-position sensors: beam break = pin LOW (INPUT_PULLUP).
// Dome sensor: idle LOW; dome open = pin HIGH (INPUT_PULLDOWN).
//
// NOTE: GPIO45 and GPIO46 are ESP32-S3 strapping pins (VDD_SPI / boot mode).
// They are safe to use as GPIO after boot; ensure external pull resistors
// do not force unsafe logic levels at reset.
// ---------------------------------------------------------------------------
constexpr uint8_t PIN_PG1 = 46; // pellet sensor; trigger = LOW – strapping pin
constexpr uint8_t PIN_PG2 = 45; // load-position sensor; trigger = LOW – strapping pin
constexpr uint8_t PIN_PG3 = 44; // dome sensor; trigger = HIGH (dome open)

// ---------------------------------------------------------------------------
// Sensing / user IO
// ---------------------------------------------------------------------------
constexpr uint8_t PIN_PRESENCE = 5;  // J3 pin 3 via R29 (510 ohm). ESP32 touchRead
constexpr uint8_t PIN_TOUCH    = PIN_PRESENCE; // alias — prefer PIN_PRESENCE
constexpr uint8_t PIN_STATUS_LED = 39; // RGB / status LED
constexpr uint8_t PIN_LED_IO_9   = 9;  // LED_IO_09
constexpr uint8_t PIN_LED_IO_10  = 10; // LED_IO_10
constexpr uint8_t PIN_BTN        = 11; // BTN_IO_11
constexpr uint8_t PIN_USER_IO_6  = 6;  // User_IO_6
constexpr uint8_t PIN_PGX        = PIN_USER_IO_6; // alternate load-sensor bring-up input
constexpr uint8_t PIN_USER_IO_7  = 7;  // User_IO_7
constexpr uint8_t PIN_POWER_ST   = 15; // Power_ST

} // namespace sfm
