"""VC 接続（幽霊の voice state・権限・タイムアウト）。

本物の Discord には繋がないが、connect の前に何をするかは偽物で追える。
"""

from __future__ import annotations

import asyncio

import pytest

import bot


class FakePermissions:
    def __init__(self, connect: bool = True, speak: bool = True) -> None:
        self.connect = connect
        self.speak = speak


class FakeVoice:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.channel = None
        self.played = 0
        self.stopped = 0
        self.disconnected = False

    def is_connected(self) -> bool:
        return self.connected

    def is_playing(self) -> bool:
        return False

    def play(self, source, after=None) -> None:
        self.played += 1
        self.source = source
        self.after = after

    def stop(self) -> None:
        self.stopped += 1

    async def disconnect(self, force: bool = False) -> None:
        self.disconnected = True
        self.connected = False


class FakeMember:
    def __init__(self, voice=None) -> None:
        self.voice = voice


class FakeGuild:
    def __init__(self, permissions: FakePermissions, me_voice=None, voice_client=None) -> None:
        self.permissions = permissions
        self.me = FakeMember(me_voice)
        self.voice_client = voice_client
        self.cleared: list = []
        self.connected_to = None

    async def change_voice_state(self, channel=None, **kwargs) -> None:
        self.cleared.append(channel)


class FakeChannel:
    def __init__(self, guild: FakeGuild, fail: int = 0, permissions: FakePermissions | None = None) -> None:
        self.guild = guild
        self.id = 42
        self.name = "VC"
        self.calls: list[dict] = []
        self.fail = fail
        self.permissions = permissions or guild.permissions

    def permissions_for(self, member):
        return self.permissions

    async def connect(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail > 0:
            self.fail -= 1
            raise asyncio.TimeoutError()
        self.guild.connected_to = self
        return FakeVoice()


def make_bridge() -> bot.SrsBridge:
    bridge = bot.SrsBridge()
    bridge.state = {}
    return bridge


def test_refuses_without_connect_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    guild = FakeGuild(FakePermissions(connect=False))
    channel = FakeChannel(guild)
    bridge = make_bridge()

    with pytest.raises(bot.VoiceJoinError, match="Connect"):
        asyncio.run(bridge._join_voice(channel))

    assert channel.calls == []  # 繋ぎにいかない


def test_refuses_without_speak_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    guild = FakeGuild(FakePermissions(speak=False))
    channel = FakeChannel(guild)
    bridge = make_bridge()

    with pytest.raises(bot.VoiceJoinError, match="Speak"):
        asyncio.run(bridge._join_voice(channel))


def test_clears_a_leftover_voice_state_before_connecting(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    guild = FakeGuild(FakePermissions(), me_voice=object())  # 居るはずのない voice state
    channel = FakeChannel(guild)
    bridge = make_bridge()

    asyncio.run(bridge._join_voice(channel))

    assert guild.cleared == [None]  # 先に抜ける
    assert channel.calls and channel.calls[0]["self_deaf"] is True
    assert bridge.voice is not None and bridge.voice.played == 1


def test_disconnects_an_existing_client_first(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    old = FakeVoice()
    guild = FakeGuild(FakePermissions(), voice_client=old)
    channel = FakeChannel(guild)
    bridge = make_bridge()

    asyncio.run(bridge._join_voice(channel))

    assert old.disconnected is True
    assert channel.calls


def test_retries_once_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    guild = FakeGuild(FakePermissions())
    channel = FakeChannel(guild, fail=1)
    bridge = make_bridge()

    asyncio.run(bridge._join_voice(channel))

    assert len(channel.calls) == 2
    assert bridge.voice is not None


def test_gives_up_with_a_readable_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    guild = FakeGuild(FakePermissions())
    channel = FakeChannel(guild, fail=2)
    bridge = make_bridge()

    with pytest.raises(bot.VoiceJoinError, match="TimeoutError"):
        asyncio.run(bridge._join_voice(channel))


def _voice_with_dave(protocol: int, encryptable: bool):
    import types

    state = types.SimpleNamespace(dave_protocol_version=protocol, can_encrypt=encryptable)
    return types.SimpleNamespace(_connection=state)


def test_wait_for_dave_is_instant_without_dave():
    bridge = make_bridge()
    bridge.voice = _voice_with_dave(protocol=0, encryptable=False)

    assert asyncio.run(bridge._wait_for_dave()) is True


def test_wait_for_dave_is_instant_when_ready():
    bridge = make_bridge()
    bridge.voice = _voice_with_dave(protocol=1, encryptable=True)

    assert asyncio.run(bridge._wait_for_dave()) is True


def test_wait_for_dave_gives_up_when_never_ready():
    bridge = make_bridge()
    bridge.voice = _voice_with_dave(protocol=1, encryptable=False)

    assert asyncio.run(bridge._wait_for_dave(timeout=0)) is False


async def _no_sleep(*_args, **_kwargs) -> None:
    return None
