"""
lux.py — onboard VEML7700 ambient-light sensor (base station HAT v1.1).

The meter sits on the Pi's I2C1 bus (GPIO2 SDA, GPIO3 SCL) at 7-bit address
0x10. The HAT adds no pull-ups; the Pi's own pull-ups on those pins are the
bus pull-ups. A machine with no sensor, or no I2C bus, is remembered after
the first failed open so the engine does not probe it again.

Conversion follows the VEML7700 datasheet resolution table (gain 1 at 100 ms
integration is 0.0576 lx/count; other gains scale from that) and the
non-linearity correction in Vishay application note 84323 for readings
above 1000 lux.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

ADDR = 0x10
REG_CONF = 0x00
REG_ALS = 0x04
IT_MS = 100
LUX_INTERVAL_S = 60.0

# Least sensitive first. 1/8 covers room light through bright overheads
# (about 30 klx full scale at 100 ms). Dimmer rooms step toward gain 2.
GAINS: Sequence[str] = ("1/8", "1/4", "1", "2")

# ALS_GAIN bits [12:11]. Integration time stays at 100 ms (bits [9:6] = 0)
# and ALS_SD stays 0 so the device runs continuously.
_GAIN_BITS = {"1/8": 0b10, "1/4": 0b11, "1": 0b00, "2": 0b01}

# Typical lux per count at 100 ms integration.
_RESOLUTION = {"1/8": 0.4608, "1/4": 0.2304, "1": 0.0576, "2": 0.0288}

# A count this high is close to the 16-bit ceiling; step to a lower gain.
_HIGH_COUNTS = 20000
# A count this low is too coarse; step to a higher gain.
_LOW_COUNTS = 100

# Vishay application note 84323. Applied to the uncorrected lux value.
_CORR_A = 6.0135e-13
_CORR_B = -9.3924e-9
_CORR_C = 8.1488e-5
_CORR_D = 1.0023


@dataclass(frozen=True)
class LuxSample:
    """One converted reading. ``gain`` is the setting that produced ``raw``."""

    lux: float
    raw: int
    gain: str
    it_ms: int


def conf_word(gain: str) -> int:
    """16-bit configuration word for continuous 100 ms integration at ``gain``."""
    return _GAIN_BITS[gain] << 11


def counts_to_lux(raw: int, gain: str) -> float:
    """Lux from an ALS count at ``gain`` and 100 ms integration.

    Readings above 1000 lux are passed through the Vishay correction
    polynomial. The result is not rounded.
    """
    lux = raw * _RESOLUTION[gain]
    if lux <= 1000.0:
        return lux
    return (
        _CORR_A * lux ** 4
        + _CORR_B * lux ** 3
        + _CORR_C * lux ** 2
        + _CORR_D * lux
    )


class LuxMeter:
    """Reads the VEML7700. ``bus`` is an SMBus-like object for tests.

    ``unavailable`` is a short reason once the bus or the part cannot be
    used, and None while reads are still worth trying. After it is set,
    ``read`` does not touch the bus again.
    """

    def __init__(
        self,
        bus: Any = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self._bus = bus
        self._sleeper = sleeper
        self._gain = GAINS[0]
        self._configured = False
        self.unavailable: Optional[str] = None

    def read(self) -> Optional[LuxSample]:
        """One sample, stepping the gain at most once if the count is extreme."""
        if self.unavailable:
            return None
        try:
            bus = self._open()
            if not self._configured:
                self._write_gain(bus)
                self._sleeper(IT_MS / 1000.0)
                self._configured = True
            raw = self._read_als(bus)
            nxt = self._next_gain(raw)
            if nxt is not None:
                self._gain = nxt
                self._write_gain(bus)
                # The conversion already in progress used the old gain.
                # Wait it out, then one new integration, before trusting the count.
                self._sleeper(2 * IT_MS / 1000.0)
                raw = self._read_als(bus)
            return LuxSample(
                lux=counts_to_lux(raw, self._gain),
                raw=raw,
                gain=self._gain,
                it_ms=IT_MS,
            )
        except OSError as exc:
            self.unavailable = str(exc) or "lux sensor not available"
            return None

    def _next_gain(self, raw: int) -> Optional[str]:
        idx = GAINS.index(self._gain)
        if raw >= _HIGH_COUNTS and idx > 0:
            return GAINS[idx - 1]
        if raw < _LOW_COUNTS and idx < len(GAINS) - 1:
            return GAINS[idx + 1]
        return None

    def _write_gain(self, bus: Any) -> None:
        bus.write_word_data(ADDR, REG_CONF, conf_word(self._gain))

    def _read_als(self, bus: Any) -> int:
        return int(bus.read_word_data(ADDR, REG_ALS)) & 0xFFFF

    def _open(self) -> Any:
        if self._bus is not None:
            return self._bus
        try:
            from smbus2 import SMBus
        except ImportError as exc:
            raise OSError("smbus2 is not installed") from exc
        try:
            self._bus = SMBus(1)
        except OSError as exc:
            raise OSError(f"I2C bus 1 is not available ({exc})") from exc
        return self._bus
