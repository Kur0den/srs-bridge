"""コマンドの受け答え（defer の順番と、ch ごとの設定）。

Discord の「応答がありませんでした」は、3 秒以内に ACK しないか、
defer したあとに `interaction.response` を触ると出る。ここでその順番を見る。
"""

from __future__ import annotations

import asyncio
import json
import types

import discord
from discord import app_commands

import bot


def _reply_text(content: str | None, embed: discord.Embed | None) -> str:
    """Fake が受け取った返事をテキスト 1 本に直す（embed なら description）。"""
    if content:
        return content
    if embed is None:
        return ""
    return str(embed.description or "")


def _embed_data(embed: discord.Embed | None) -> dict:
    return dict(embed.to_dict()) if embed is not None else {}


class FakeResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.sent: list[str] = []
        self.embeds: list[dict] = []

    async def defer(self) -> None:
        assert not self.deferred and not self.sent, "もう応答済み"
        self.deferred = True

    async def send_message(
        self,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        ephemeral: bool = False,
    ) -> None:
        assert not self.deferred, "defer したあとに response.send_message は使えない"
        self.sent.append(_reply_text(content, embed))
        self.embeds.append(_embed_data(embed))


class FakeFollowup:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.sent: list[str] = []
        self.embeds: list[dict] = []

    async def send(
        self,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        ephemeral: bool = False,
    ) -> None:
        assert self.response.deferred or self.response.sent, "ACK 前に followup は使えない"
        self.sent.append(_reply_text(content, embed))
        self.embeds.append(_embed_data(embed))


class FakeInteraction:
    def __init__(self, voice=None) -> None:
        self.response = FakeResponse()
        self.followup = FakeFollowup(self.response)
        self.user = types.SimpleNamespace(voice=voice)
        self.channel = None


class FakeSrs:
    def __init__(self) -> None:
        self.last: list[tuple[float, str]] = []
        self.guid = "S" * 22
        self.roster: list[dict] = []

    def set_radios(self, radios) -> None:
        self.last = list(radios)

    def clients(self) -> list[dict]:
        return list(self.roster)


def commands_of(bridge: bot.SrsBridge) -> dict:
    return {command.name: command for command in bridge.tree.get_commands()}


def run(bridge: bot.SrsBridge, name: str, interaction: FakeInteraction, *args):
    asyncio.run(commands_of(bridge)[name].callback(interaction, *args))


def test_join_without_a_voice_channel_defers_then_replies():
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "join", interaction)

    assert interaction.response.deferred
    assert interaction.followup.sent == ["先に VC に入ってね"]


def test_leave_when_not_connected_defers_then_replies():
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "leave", interaction)

    assert interaction.response.deferred
    assert interaction.followup.sent == ["まだ居ないの"]


def test_tune_sets_one_channel_and_keeps_the_other(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bridge = bot.SrsBridge()
    bridge.srs = FakeSrs()

    first = FakeInteraction()
    run(bridge, "tune", first, app_commands.Choice(name="ch1", value=1), 248.22, None)
    second = FakeInteraction()
    run(
        bridge,
        "tune",
        second,
        app_commands.Choice(name="ch2", value=2),
        30.0,
        app_commands.Choice(name="FM", value="fm"),
    )

    assert bridge.slots == [(248.22, "am"), (30.0, "fm")]
    assert bridge.srs.last == [(248.22, "am"), (30.0, "fm")]
    assert "ch1 = 248.220 AM" in second.followup.sent[-1]
    assert "ch2 = 30.000 FM" in second.followup.sent[-1]


def test_tune_without_frequency_clears_that_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bridge = bot.SrsBridge()
    bridge.srs = FakeSrs()
    bridge.slots = [(248.22, "am"), (30.0, "fm")]

    interaction = FakeInteraction()
    run(bridge, "tune", interaction, app_commands.Choice(name="ch1", value=1), None, None)

    assert bridge.slots == [None, (30.0, "fm")]
    assert bridge.srs.last == [(30.0, "fm")]
    assert "ch1 = 空" in interaction.followup.sent[-1]


def test_tune_requires_a_connection_first():
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "tune", interaction, app_commands.Choice(name="ch1", value=1), 248.22, None)

    assert interaction.response.deferred is False
    assert interaction.response.sent == ["先に /connect してね"]


def test_test_command_reports_how_far_the_tone_got(monkeypatch):
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    bridge = bot.SrsBridge()
    bridge.voice = types.SimpleNamespace(is_connected=lambda: True)
    bridge.source = bot.RadioAudioSource(bridge.mixer)
    interaction = FakeInteraction()

    run(bridge, "test", interaction)

    assert interaction.response.deferred
    message = interaction.followup.sent[-1]
    assert "読んだ回数" in message
    assert "まだ残ってる" in message


def test_fx_command_switches_and_saves(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE_PATH", state_file)
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "fx", interaction, app_commands.Choice(name="band", value="band"))

    assert bridge.mixer.fx == "band"
    assert json.loads(state_file.read_text(encoding="utf-8"))["fx"] == "band"
    assert "band" in interaction.response.sent[-1]


def test_fx_command_without_argument_reports_current():
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "fx", interaction, None)

    assert interaction.response.sent
    assert interaction.response.embeds[-1]["title"] == "エフェクト"


def _roster_entry(guid: str, name: str, radios: list[tuple[float, str]]) -> dict:
    from srs import protocol

    return {
        "ClientGuid": guid,
        "Name": name,
        "RadioInfo": {"radios": protocol.build_radios(radios)},
    }


def test_who_lists_names_by_frequency_and_hides_self():
    bridge = bot.SrsBridge()
    fake = FakeSrs()
    fake.roster = [
        _roster_entry(fake.guid, "SRS-BridgeChan", [(248.22, "am")]),
        _roster_entry("A" * 22, "Alpha", [(248.22, "am"), (30.0, "fm")]),
        _roster_entry("B" * 22, "Bravo", [(248.22, "am")]),
        _roster_entry("C" * 22, "Charlie", [(30.0, "fm")]),
    ]
    bridge.srs = fake
    interaction = FakeInteraction()

    run(bridge, "who", interaction)

    assert interaction.response.sent == [
        "30.000 FM — Alpha, Charlie\n248.220 AM — Alpha, Bravo"
    ]
    embed = interaction.response.embeds[-1]
    assert embed["title"] == "周波数にいる人"
    assert embed["color"] == bot.COLORS["info"]


def test_who_requires_a_connection():
    bridge = bot.SrsBridge()
    interaction = FakeInteraction()

    run(bridge, "who", interaction)

    assert interaction.response.sent == ["SRS に繋がってないの"]
    assert interaction.response.embeds[-1]["color"] == bot.COLORS["error"]


def test_who_when_nobody_is_tuned():
    bridge = bot.SrsBridge()
    fake = FakeSrs()
    fake.roster = [_roster_entry(fake.guid, "SRS-BridgeChan", [(248.22, "am")])]
    bridge.srs = fake
    interaction = FakeInteraction()

    run(bridge, "who", interaction)

    assert interaction.response.sent == ["誰も周波数に乗ってないみたい"]


async def _no_sleep(*_args, **_kwargs) -> None:
    return None
