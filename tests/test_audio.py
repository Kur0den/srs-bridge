"""Mixer とリミッタ。libopus が無い環境では Opus まわりだけ飛ばす。"""

from __future__ import annotations

from array import array

import pytest

from srs.audio import FRAME_BYTES, FRAME_SAMPLES, GainLimiter, Mixer, OpusError, OpusStream


def tone(value: int, samples: int = FRAME_SAMPLES) -> bytes:
    return array("h", [value] * samples).tobytes()


def stereo_values(payload: bytes) -> list[int]:
    samples = array("h")
    samples.frombytes(payload)
    return list(samples)


def test_read_returns_one_discord_frame():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.push(0, tone(1000))

    out = mixer.read()

    assert len(out) == FRAME_BYTES == 3840
    values = stereo_values(out)
    assert values[0] == values[1]  # 左右同じ


def test_silence_when_nothing_buffered():
    mixer = Mixer()
    mixer.add_radio(0)

    assert mixer.read() == bytes(FRAME_BYTES)


def test_two_radios_are_summed():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.add_radio(1)
    mixer.push(0, tone(1000))
    mixer.push(1, tone(500))

    out = stereo_values(mixer.read())

    assert out[0] == 1500


def test_short_chunk_is_held_not_dropped():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.push(0, tone(1000, FRAME_SAMPLES // 2))

    first = stereo_values(mixer.read())
    assert first[0] == 0  # 足りないので無音
    assert mixer.pending(0) == FRAME_SAMPLES  # 半分は残っている

    mixer.push(0, tone(1000, FRAME_SAMPLES // 2))
    second = stereo_values(mixer.read())
    assert second[0] == 1000
    assert mixer.pending(0) == 0


def test_dropped_radio_stops_contributing():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.add_radio(1)
    mixer.push(0, tone(800))
    mixer.drop_radio(1)

    out = stereo_values(mixer.read())

    assert out[0] == 800


def test_local_push_is_mixed_in():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.push_local(tone(1000))

    out = stereo_values(mixer.read())

    assert out[0] == 1000
    assert mixer.local_pending() == 0


def test_clear_also_drops_local():
    mixer = Mixer()
    mixer.push_local(tone(1000))

    mixer.clear()

    assert mixer.local_pending() == 0


def test_loud_negative_sum_does_not_overflow():
    # 2ch とも大きな負の値。array('h') に足すと OverflowError で落ちていた（無音になる）。
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.add_radio(1)
    mixer.push(0, tone(-32000))
    mixer.push(1, tone(-32000))

    values = stereo_values(mixer.read())

    assert all(-32768 <= value <= 32767 for value in values)
    assert values[0] < 0  # 無音になっていない


def test_loud_positive_sum_does_not_overflow():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)
    mixer.add_radio(1)
    mixer.push(0, tone(32000))
    mixer.push(1, tone(32000))

    values = stereo_values(mixer.read())

    assert all(-32768 <= value <= 32767 for value in values)
    assert values[0] > 0


def test_fx_can_be_switched_on_the_mixer():
    mixer = Mixer(fx="band")
    mixer.add_radio(0)
    mixer.push(0, tone(1000))

    assert mixer.fx == "band"
    assert mixer.set_fx("off") == "off"
    values = stereo_values(mixer.read())
    assert values[0] > 1500  # off なら素の値（+6 dB）


def test_srs_fx_keeps_output_frame_size():
    mixer = Mixer(fx="srs")
    mixer.add_radio(0)
    mixer.push(0, tone(1000))

    out = mixer.read()

    assert len(out) == FRAME_BYTES
    assert any(value != 0 for value in stereo_values(out))


def test_srs_fx_is_silent_when_idle():
    mixer = Mixer(fx="srs")

    out = mixer.read()

    assert len(out) == FRAME_BYTES
    assert set(stereo_values(out)) == {0}


def test_take_peak_returns_max_since_last_call():
    mixer = Mixer(gain_db=0.0, ceiling=1.0)
    mixer.add_radio(0)

    mixer.push(0, tone(1000))
    mixer.read()
    assert mixer.take_peak() == 1000
    assert mixer.take_peak() == 0  # 取り出したらリセット

    mixer.read()  # 無音
    assert mixer.take_peak() == 0


def test_gain_amplifies_quiet_input():
    limiter = GainLimiter(gain_db=6.0, ceiling=0.708)
    out = limiter.process(array("h", [1000]))

    assert 1900 <= out[0] <= 2100  # +6 dB でおよそ 2 倍


def test_limiter_stays_under_ceiling_without_flat_clipping():
    limiter = GainLimiter(gain_db=0.0, ceiling=0.708)
    out = limiter.process(array("h", [24000, 32000]))

    ceiling_counts = int(round(0.708 * 32767))
    assert all(value < ceiling_counts for value in out)  # 天井を越えない＝割らない
    assert out[0] < out[1]  # 平らに潰れていない（大きい入力ほど大きい）


def test_negative_samples_keep_sign():
    limiter = GainLimiter(gain_db=6.0, ceiling=0.708)
    out = limiter.process(array("h", [-1000]))

    assert out[0] < 0


def test_opus_roundtrip():
    try:
        stream = OpusStream()
    except OpusError as exc:
        pytest.skip(f"libopus が無い: {exc}")

    try:
        import opuslib

        encoder = opuslib.Encoder(48000, 1, opuslib.APPLICATION_VOIP)
        packet = encoder.encode(tone(0, FRAME_SAMPLES), FRAME_SAMPLES)
        pcm = stream.decode(packet)
    except Exception as exc:  # pragma: no cover - 環境依存
        pytest.skip(f"libopus で往復できない: {exc}")
    finally:
        stream.close()

    assert len(pcm) > 0
    assert len(pcm) % 2 == 0
