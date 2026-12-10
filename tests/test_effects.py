"""ラジオ風エフェクト（帯域制限とノイズ床）。"""

from __future__ import annotations

import math

import pytest

from srs.effects import MODES, RadioEffect

RATE = 48000


def tone(freq: float, samples: int = 4800, amp: int = 8000) -> list[int]:
    return [int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(samples)]


def peak(values: list[int], skip: int = 960) -> int:
    """フィルタが落ち着いてからの最大振幅。"""
    return max((abs(value) for value in values[skip:]), default=0)


def test_off_is_passthrough():
    samples = tone(1000, 480)

    assert RadioEffect("off").process(samples) == samples


def test_band_keeps_speech_band_and_cuts_the_edges():
    low = peak(RadioEffect("band").process(tone(100)))
    mid = peak(RadioEffect("band").process(tone(1000)))
    high = peak(RadioEffect("band").process(tone(15000)))

    assert mid > low * 2  # 100 Hz は落ちる
    assert mid > high * 2  # 15 kHz も落ちる（1 次なので 8 kHz だと半分くらいしか落ちない）
    assert mid > 1000  # 1 kHz は通る


def test_band_keeps_silence_silent():
    effect = RadioEffect("band")

    out = effect.process([0] * 4800)

    assert set(out) == {0}


def test_srs_is_silent_when_nothing_is_transmitting():
    out = RadioEffect("srs").process([0] * 4800)

    assert set(out) == {0}


def test_srs_lifts_quiet_input():
    band = peak(RadioEffect("band").process(tone(1000, amp=3000)))
    srs = peak(RadioEffect("srs").process(tone(1000, amp=3000)))

    assert srs > band  # makeup で持ち上がる


def test_srs_compresses_loud_input():
    band = peak(RadioEffect("band").process(tone(1000, amp=25000)))
    srs = peak(RadioEffect("srs").process(tone(1000, amp=25000)))

    assert srs < band  # 大きいところは潰れる（密度が出る）
    assert srs > band * 0.4  # 潰しすぎて消えてはいない


def test_output_stays_in_int16_range():
    out = RadioEffect("srs").process(tone(1000, 4800, amp=30000))

    assert all(-32768 <= value <= 32767 for value in out)


def test_set_mode_validates():
    effect = RadioEffect("off")

    assert effect.set_mode("band") == "band"
    with pytest.raises(ValueError):
        effect.set_mode("nope")


def test_modes_are_listed():
    assert MODES == ("off", "band", "srs")
