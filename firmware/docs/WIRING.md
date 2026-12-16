# Wiring map

Firmware pin names → physical job on the **SFM v1.1** board (firmware 1.1.x). Source of truth: `[src/hardware/SFMPins.h](../src/hardware/SFMPins.h)`.
Board v1.0 uses firmware 1.0.2, where AEI is GPIO14 and there is no shield pin.
Cycle behaviour for the sensors: [DISPENSE_CYCLE.md](DISPENSE_CYCLE.md).

## Symbol → job


| Symbol          | Job                               | GPIO    | Notes                                                                       |
| --------------- | --------------------------------- | ------- | --------------------------------------------------------------------------- |
| **PG1**         | Pellet sensor                     | 46      | Beam break = LOW (`INPUT_PULLUP`). ESP32-S3 strapping pin — safe after boot |
| **PG2**         | Load-position sensor              | 45      | Beam break = LOW (`INPUT_PULLUP`). Actuator at load height. Strapping pin   |
| **PG3**         | Dome sensor                       | 44      | Dome open = HIGH (`INPUT_PULLDOWN`). Idle LOW                               |
| **M1**          | Pellet motor (feed wheel)         | 35–38   | 28BYJ-48 via ULN2003                                                        |
| **M2**          | Actuator motor (elevator / plate) | 40–43   | 28BYJ-48 via ULN2003                                                        |
| **Touch**       | Animal presence sensor            | 5       | J3 pin 3, through R29 (510 ohm). Capacitive `touchRead`; presence = raw > threshold |
| **Shield**      | Touch shield conductor            | 14      | J3 pin 1, through R12 (0 ohm). Held LOW in 1.1.0; shield driver is off      |
| **STATUS_LED**  | Status LED                        | 39      | Fault / discovery / ping blink. 10k pulldown (R28) holds it off at boot     |
| **LED 9**       | Dome mirror (when enabled)        | 9       | Also boot / discovery / button-hold                                         |
| **LED 10**      | Pellet-sensor mirror              | 10      | Debounced PG1                                                               |
| **BTN**         | User button                       | 11      | Active LOW; long-press clears NVS node ID                                   |
| **AEI**         | Address Enable In                 | 16      | RJ45 IN pin 4, through R33 (100 ohm). Daisy-chain discovery in              |
| **AEO**         | Address Enable Out                | 47      | RJ45 OUT pin 4, through R31 (100 ohm). Daisy-chain discovery out            |
| **CAN TX / RX** | TWAI                              | 33 / 13 | 250 kbps                                                                    |




## Motors (coil pins)

AccelStepper `HALF4WIRE` argument order: `(A1, A3, A2, A4)` = Orange, Pink, Yellow, Blue.


| Motor  | Job            | A1 (Orange) | A2 (Yellow) | A3 (Pink) | A4 (Blue) |
| ------ | -------------- | ----------- | ----------- | --------- | --------- |
| **M1** | Pellet motor   | GPIO35      | GPIO36      | GPIO37    | GPIO38    |
| **M2** | Actuator motor | GPIO40      | GPIO41      | GPIO42    | GPIO43    |


M2 direction in firmware: **+speed = UP**, **−speed = DOWN**.

## Sensors (quick check)


| Sensor           | Symbol   | Asserted when           | Live LED |
| ---------------- | -------- | ----------------------- | -------- |
| Pellet on plate  | PG1      | Beam broken (LOW)       | LED 10   |
| At load position | PG2      | Beam broken (LOW)       | —        |
| Dome open        | PG3      | Pin HIGH                | LED 9    |
| Animal present   | PRESENCE | `touchRead` > threshold | —        |
| Shield           | SHIELD   | Output held LOW         | —        |

## v1.1 hardware notes

These changes are electrical only. CAN, AEO, and the spare RJ45 lines stay on the same GPIOs, and the CAN protocol is unchanged. AEI's move to GPIO16 is in the table above.

- GPIO12, GPIO26, and GPIO47 each have a 100 ohm series resistor and a PESD5V0L5UY clamp. `TERM_EN` (RJ45 OUT pin 7) is clamped the same way.
- RJ45 pins 3 and 5 on both jacks are GND. On v1.0 they were not connected.
- The CAN transceiver slope-control resistor (R11, Rs pin) is 0 ohm, so the transceiver runs in high-speed mode. 250 kbps is unchanged.
- The touch connector is J3: pin 1 shield, pin 2 GND, pin 3 touch. v1.0 used a 2-pin touch connector.


