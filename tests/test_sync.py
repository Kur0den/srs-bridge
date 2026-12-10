"""TCP 同期メッセージの形。"""

from __future__ import annotations

import json

from srs import protocol


def parse(payload: bytes) -> dict:
    assert payload.endswith(b"\n")
    return json.loads(payload.decode("utf-8"))


def test_sync_has_required_shape():
    message = parse(protocol.build_sync("SRS-BridgeChan", "A" * 22, "blue", [(248.22, "am")]))

    assert message["MsgType"] == protocol.MESSAGE_TYPES["SYNC"]
    assert isinstance(message["MsgType"], int)  # 文字列だとサーバが黙って捨てる
    assert message["Version"] == protocol.PROTOCOL_VERSION

    client = message["Client"]
    assert client["ClientGuid"] == "A" * 22
    assert client["Name"] == "SRS-BridgeChan"
    assert client["Coalition"] == 2  # blue

    radios = client["RadioInfo"]["radios"]
    assert len(radios) == protocol.MAX_RADIOS
    assert radios[0]["freq"] == 248_220_000.0  # Hz
    assert radios[0]["modulation"] == protocol.MODULATIONS["am"]
    assert radios[1]["modulation"] == protocol.MODULATIONS["disabled"]


def test_each_radio_keeps_its_own_modulation():
    message = parse(
        protocol.build_radio_update("b", "B" * 22, "red", [(248.22, "am"), (30.0, "fm")])
    )
    radios = message["Client"]["RadioInfo"]["radios"]

    assert message["MsgType"] == protocol.MESSAGE_TYPES["RADIO_UPDATE"]
    assert isinstance(message["MsgType"], int)
    assert message["Client"]["Coalition"] == 1  # red
    assert radios[0]["freq"] == 248_220_000.0
    assert radios[0]["modulation"] == protocol.MODULATIONS["am"]
    assert radios[1]["freq"] == 30_000_000.0
    assert radios[1]["modulation"] == protocol.MODULATIONS["fm"]
    assert radios[2]["modulation"] == protocol.MODULATIONS["disabled"]


def test_empty_radio_list_turns_everything_off():
    message = parse(protocol.build_radio_update("b", "C" * 22, "blue", []))

    modulations = {radio["modulation"] for radio in message["Client"]["RadioInfo"]["radios"]}
    assert modulations == {protocol.MODULATIONS["disabled"]}


def test_ping_and_eam_password():
    ping = parse(protocol.build_ping())
    assert ping["MsgType"] == protocol.MESSAGE_TYPES["PING"]
    assert isinstance(ping["MsgType"], int)

    eam = parse(protocol.build_eam_password("b", "C" * 22, "blue", [(248.22, "am")], "hunter2"))
    assert eam["MsgType"] == protocol.MESSAGE_TYPES["EXTERNAL_AWACS_MODE_PASSWORD"]
    assert eam["ExternalAWACSModePassword"] == "hunter2"
    assert len(eam["Client"]["RadioInfo"]["radios"]) == protocol.MAX_RADIOS


def test_message_name_accepts_numbers_and_strings():
    assert protocol.message_name(2) == "SYNC"
    assert protocol.message_name(6) == "VERSION_MISMATCH"
    assert protocol.message_name("SYNC") == "SYNC"
    assert protocol.message_name(99) == "99"
