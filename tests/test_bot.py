"""ボットの組み立て（トークン無しでコマンドだけ確かめる）。"""

from __future__ import annotations

import json

import bot
from srs.audio import FRAME_SAMPLES
from srs.protocol import VoiceFrame


class FakeSrs:
    def radios(self):
        return [(248.22, "am")]

    def set_radios(self, radios):
        self.last = radios


class FakeDecoder:
    def __init__(self) -> None:
        self.packets = 0

    def decode(self, packet: bytes) -> bytes:
        self.packets += 1
        return b"\x01\x00" * FRAME_SAMPLES


def frame_for(freq_mhz: float) -> VoiceFrame:
    return VoiceFrame(
        frequencies=(freq_mhz * 1e6,),
        modulations=(0,),
        encryptions=(0,),
        unit_id=1,
        packet_id=1,
        hops=0,
        transmission_guid="a" * 22,
        peer_guid="b" * 22,
        audio=b"\x00" * 8,
    )


def bridge_with(freqs: list[float]) -> bot.SrsBridge:
    instance = bot.SrsBridge()
    instance.srs = FakeSrs()
    instance.decoder = FakeDecoder()
    instance.mixer.sync_keys(freqs)
    return instance


def test_commands_are_registered():
    instance = bot.SrsBridge()

    names = {command.name for command in instance.tree.get_commands()}

    assert names == {
        "presets",
        "connect",
        "disconnect",
        "join",
        "leave",
        "test",
        "fx",
        "tune",
        "status",
        "who",
    }


def test_default_name_is_set():
    assert bot.NAME
    assert len(bot.NAME) <= 64


def test_frame_for_configured_frequency_reaches_mixer():
    instance = bridge_with([248.22])

    instance._on_frame(frame_for(248.22))

    assert instance.mixer.pending(248.22) == FRAME_SAMPLES * 2


def test_frame_for_other_frequency_is_ignored():
    instance = bridge_with([248.22])

    instance._on_frame(frame_for(120.3))

    assert instance.mixer.pending(248.22) == 0


def test_two_frequencies_both_get_audio():
    instance = bridge_with([248.22, 30.0])

    instance._on_frame(frame_for(248.22))
    instance._on_frame(frame_for(30.0))

    assert instance.mixer.pending(248.22) == FRAME_SAMPLES * 2
    assert instance.mixer.pending(30.0) == FRAME_SAMPLES * 2


def test_slots_compact_when_one_is_empty():
    instance = bot.SrsBridge()
    instance.slots = [None, (30.0, "fm")]

    assert instance._radios() == [(30.0, "fm")]


def test_radios_label_reads_per_channel_mod():
    assert bot.radios_label([(248.22, "am"), (30.0, "fm")]) == "248.220 AM / 30.000 FM"
    assert bot.radios_label([]) == "なし"


def test_sync_output_updates_srs_mixer_and_state(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE_PATH", state_file)
    instance = bot.SrsBridge()
    instance.srs = FakeSrs()
    instance.slots = [(248.22, "am"), (30.0, "fm")]

    instance._sync_output()

    assert instance.srs.last == [(248.22, "am"), (30.0, "fm")]
    assert instance.mixer.keys() == [248.22, 30.0]
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["radios"] == [[248.22, "am"], [30.0, "fm"]]


def test_sync_output_drops_a_cleared_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    instance = bot.SrsBridge()
    instance.srs = FakeSrs()
    instance.mixer.sync_keys([248.22, 30.0])
    instance.slots = [None, (30.0, "fm")]

    instance._sync_output()

    assert instance.srs.last == [(30.0, "fm")]
    assert instance.mixer.keys() == [30.0]


def test_latency_text_handles_infinity():
    import types as _types

    assert bot._latency_text(_types.SimpleNamespace(latency=float("inf"))) == "inf"
    assert bot._latency_text(_types.SimpleNamespace(latency=float("nan"))) == "inf"
    assert bot._latency_text(_types.SimpleNamespace(latency=0.05)) == "50ms"


def test_patch_dave_transitions_prepares_and_executes():
    """discord.py が呼ばない prepare/execute を、こちらの patch が補う。"""
    import asyncio
    import types

    from discord.gateway import DiscordVoiceWebSocket
    from discord.voice_state import VoiceConnectionState

    bot.patch_dave_transitions()
    calls: list[tuple] = []
    session = types.SimpleNamespace(
        prepare_transition=lambda tid, ver: calls.append(("prepare", tid, ver)),
        execute_transition=lambda tid: calls.append(("execute", tid)) or True,
        ready=True,
    )

    async def send_as_json(payload):
        return None

    state = types.SimpleNamespace(
        dave_session=session,
        dave_protocol_version=1,
        dave_pending_transitions={49: 1},
        dave_downgraded=False,
    )
    ws = types.SimpleNamespace(_connection=state, send_as_json=send_as_json)

    asyncio.run(DiscordVoiceWebSocket.send_transition_ready(ws, 49))
    asyncio.run(VoiceConnectionState._execute_transition(state, 49))

    assert ("prepare", 49, 1) in calls
    assert ("execute", 49) in calls


def test_patch_dave_transitions_is_idempotent():
    from discord.gateway import DiscordVoiceWebSocket

    bot.patch_dave_transitions()
    first = DiscordVoiceWebSocket.send_transition_ready
    bot.patch_dave_transitions()

    assert DiscordVoiceWebSocket.send_transition_ready is first


def test_restart_playback_gives_up_when_not_in_voice():
    import asyncio

    bridge = bot.SrsBridge()
    bridge.voice = None

    asyncio.run(bridge._restart_playback())  # 何もせず返る

    assert bridge.voice is None


def test_wait_for_dave_needs_session_can_encrypt():
    import asyncio
    import types

    bridge = bot.SrsBridge()
    session = types.SimpleNamespace(can_encrypt=False)
    bridge.voice = types.SimpleNamespace(
        _connection=types.SimpleNamespace(
            dave_protocol_version=1, can_encrypt=True, dave_session=session
        )
    )

    # discord 側は can_encrypt=True でも、davey が鍵を持ってなければ待つ
    assert asyncio.run(bridge._wait_for_dave(timeout=0)) is False

    session.can_encrypt = True
    assert asyncio.run(bridge._wait_for_dave(timeout=0)) is True


def test_ensure_opus_tries_known_paths(monkeypatch):
    monkeypatch.delenv("OPUS_LIB", raising=False)
    monkeypatch.setattr(bot.discord.opus, "is_loaded", lambda: False)

    def boom():
        raise RuntimeError("既定の探索では見つからない")

    monkeypatch.setattr(bot.discord.opus._OpusStruct, "get_opus_version", staticmethod(boom))
    loaded: list[str] = []
    monkeypatch.setattr(bot.discord.opus, "load_opus", loaded.append)

    assert bot.ensure_opus() == bot.OPUS_CANDIDATES[0]
    assert loaded == [bot.OPUS_CANDIDATES[0]]


def test_ensure_opus_returns_none_when_nothing_loads(monkeypatch):
    monkeypatch.delenv("OPUS_LIB", raising=False)
    monkeypatch.setattr(bot.discord.opus, "is_loaded", lambda: False)

    def boom():
        raise RuntimeError("だめ")

    monkeypatch.setattr(bot.discord.opus._OpusStruct, "get_opus_version", staticmethod(boom))

    def refuse(name: str):
        raise OSError(f"no {name}")

    monkeypatch.setattr(bot.discord.opus, "load_opus", refuse)

    assert bot.ensure_opus() is None
