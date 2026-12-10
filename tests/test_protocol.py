"""UDP 音声パケットの読み書き。"""

from __future__ import annotations

import struct

from srs import protocol


def test_roundtrip_single_frequency():
    audio = b"\x01\x02\x03" * 10
    data = protocol.encode_voice_frame(audio, [248_220_000.0], modulation=0, unit_id=7, packet_id=42)

    frame = protocol.decode_voice_frame(data)

    assert frame is not None
    assert frame.audio == audio
    assert frame.frequencies == (248_220_000.0,)
    assert frame.modulations == (0,)
    assert frame.unit_id == 7
    assert frame.packet_id == 42
    assert frame.frequency_mhz == 248.22
    assert frame.modulation_name() == "am"


def test_roundtrip_two_frequencies():
    data = protocol.encode_voice_frame(b"x" * 5, [248_220_000.0, 120_300_000.0], modulation=1)

    frame = protocol.decode_voice_frame(data)

    assert frame is not None
    assert frame.frequencies == (248_220_000.0, 120_300_000.0)
    assert frame.modulations == (1, 1)


def test_ping_response_is_not_audio():
    assert protocol.decode_voice_frame(b"a" * protocol.GUID_LEN) is None
    assert protocol.decode_voice_frame(b"") is None


def test_truncated_packet_is_dropped():
    data = protocol.encode_voice_frame(b"abcd", [248_220_000.0])
    assert protocol.decode_voice_frame(data[:-10]) is None
    assert protocol.decode_voice_frame(data[: protocol.MIN_FRAME_LEN - 1]) is None


def test_header_length_matches_payload():
    data = protocol.encode_voice_frame(b"z" * 33, [120_300_000.0, 30_000_000.0])
    total = struct.unpack_from("<H", data, 0)[0]
    assert total == len(data)


def test_new_guid_is_22_ascii():
    guid = protocol.new_guid()
    assert len(guid) == protocol.GUID_LEN
    assert guid.isascii()
