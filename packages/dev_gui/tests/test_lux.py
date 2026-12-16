"""VEML7700 conversion and gain stepping, with no I2C hardware."""

from __future__ import annotations

import pytest

from base_station.lux import (
    ADDR,
    IT_MS,
    REG_ALS,
    REG_CONF,
    LuxMeter,
    conf_word,
    counts_to_lux,
)


class _Bus:
    def __init__(self, reads) -> None:
        self.reads = list(reads)
        self.writes: list = []
        self.read_calls = 0

    def write_word_data(self, addr, reg, data) -> None:
        self.writes.append((addr, reg, data))

    def read_word_data(self, addr, reg) -> int:
        assert addr == ADDR and reg == REG_ALS
        self.read_calls += 1
        return self.reads.pop(0)


def test_room_light_at_gain_one_is_the_datasheet_resolution() -> None:
    # 0.0576 lx/count at gain 1, 100 ms. Under 1000 lux, so no correction.
    assert counts_to_lux(1000, "1") == pytest.approx(57.6)
    assert counts_to_lux(1000, "1/8") == pytest.approx(460.8)


def test_high_count_correction_matches_the_vishay_note() -> None:
    lux = 20000 * 0.0576
    expected = (
        6.0135e-13 * lux ** 4
        - 9.3924e-9 * lux ** 3
        + 8.1488e-5 * lux ** 2
        + 1.0023 * lux
    )
    assert lux > 1000
    assert counts_to_lux(20000, "1") == pytest.approx(expected)
    assert counts_to_lux(20000, "1") != pytest.approx(lux)


def test_a_full_scale_count_steps_the_gain_down() -> None:
    sleeps: list = []
    # Already at gain 1 (more sensitive than the 1/8 start). 60000 counts is
    # near the 16-bit ceiling, so the meter steps to 1/4 and reads again.
    bus = _Bus([60000, 4000])
    meter = LuxMeter(bus=bus, sleeper=sleeps.append)
    meter._gain = "1"
    meter._configured = True

    sample = meter.read()

    assert sample is not None
    assert sample.gain == "1/4"
    assert sample.raw == 4000
    assert sample.it_ms == IT_MS
    assert sample.lux == pytest.approx(counts_to_lux(4000, "1/4"))
    assert bus.writes == [(ADDR, REG_CONF, conf_word("1/4"))]
    assert sleeps == [2 * IT_MS / 1000.0]


def test_a_dim_count_steps_the_gain_up_once() -> None:
    sleeps: list = []
    bus = _Bus([20, 80])
    meter = LuxMeter(bus=bus, sleeper=sleeps.append)

    sample = meter.read()

    assert sample is not None
    assert sample.gain == "1/4"  # one step up from the 1/8 start
    assert sample.raw == 80
    assert bus.writes[0] == (ADDR, REG_CONF, conf_word("1/8"))
    assert bus.writes[1] == (ADDR, REG_CONF, conf_word("1/4"))
    assert sleeps == [IT_MS / 1000.0, 2 * IT_MS / 1000.0]


def test_a_missing_sensor_is_remembered_and_not_probed_again() -> None:
    class _Dead:
        def __init__(self) -> None:
            self.calls = 0

        def write_word_data(self, *_args) -> None:
            self.calls += 1
            raise OSError("remote I/O error")

        def read_word_data(self, *_args) -> int:
            self.calls += 1
            raise OSError("remote I/O error")

    bus = _Dead()
    meter = LuxMeter(bus=bus, sleeper=lambda _s: None)

    assert meter.read() is None
    assert meter.unavailable == "remote I/O error"
    assert meter.read() is None
    assert bus.calls == 1
