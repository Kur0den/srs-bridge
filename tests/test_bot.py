"""ボットの組み立て（トークン無しでコマンドだけ確かめる）。"""

from __future__ import annotations

import bot
from srs.audio import FRAME_SAMPLES
from srs.protocol import VoiceFrame


class FakeSrs:
    def radios(self):
        return ((248.22,), "am")


class FakeDecoder:
    def __init__(self) -> None:
        self.packets = 0

    def decode(self, packet: bytes) -> bytes:
        self.packets += 1
        return b"\x01\x00" * FRAME_SAMPLES


def test_commands_are_registered():
    instance = bot.SrsBridge()

    names = {command.name for command in instance.tree.get_commands()}

    assert names == {"presets", "connect", "disconnect", "join", "leave", "tune", "status"}


def test_default_name_is_set():
    assert bot.NAME
    assert len(bot.NAME) <= 64


def test_frame_for_configured_frequency_reaches_mixer():
    instance = bot.SrsBridge()
    instance.srs = FakeSrs()
    instance.decoder = FakeDecoder()
    instance.mixer.add_radio(0)
    frame = VoiceFrame(
        frequencies=(248_220_000.0,),
        modulations=(0,),
        encryptions=(0,),
        unit_id=1,
        packet_id=1,
        hops=0,
        transmission_guid="a" * 22,
        peer_guid="b" * 22,
        audio=b"\x00" * 8,
    )

    instance._on_frame(frame)

    assert instance.mixer.pending(0) == FRAME_SAMPLES * 2


def test_frame_for_other_frequency_is_ignored():
    instance = bot.SrsBridge()
    instance.srs = FakeSrs()
    instance.decoder = FakeDecoder()
    instance.mixer.add_radio(0)
    frame = VoiceFrame(
        frequencies=(120_300_000.0,),
        modulations=(0,),
        encryptions=(0,),
        unit_id=1,
        packet_id=1,
        hops=0,
        transmission_guid="a" * 22,
        peer_guid="b" * 22,
        audio=b"\x00" * 8,
    )

    instance._on_frame(frame)

    assert instance.mixer.pending(0) == 0
