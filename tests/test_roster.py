"""クライアント一覧（どの周波数に誰がいるか）の読み取り。"""

from __future__ import annotations

import json

from srs import protocol
from srs.client import SrsClient


def line(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def client_entry(guid: str, name: str, radios: list[tuple[float, str]]) -> dict:
    return {
        "ClientGuid": guid,
        "Name": name,
        "Coalition": 2,
        "Seat": 0,
        "AllowRecord": True,
        "RadioInfo": {"radios": protocol.build_radios(radios)},
    }


def test_client_radios_keeps_enabled_ones_in_mhz():
    client = client_entry("A" * 22, "Alpha", [(248.22, "am"), (30.0, "fm")])

    assert protocol.client_radios(client) == [(248.22, "am"), (30.0, "fm")]


def test_client_radios_skips_disabled_and_low_freq():
    client = {
        "RadioInfo": {
            "radios": [
                {"freq": 248_220_000.0, "modulation": protocol.MODULATIONS["am"]},
                {"freq": 1.0, "modulation": protocol.MODULATIONS["disabled"]},
                {"freq": 5_000.0, "modulation": protocol.MODULATIONS["am"]},
                {"freq": "not-a-number", "modulation": protocol.MODULATIONS["am"]},
            ]
        }
    }

    assert protocol.client_radios(client) == [(248.22, "am")]


def test_client_radios_tolerates_missing_info():
    assert protocol.client_radios({}) == []
    assert protocol.client_radios({"RadioInfo": None}) == []


def test_sync_replaces_the_whole_roster():
    srs = SrsClient("127.0.0.1", 1, name="bridge", radios=[(248.22, "am")])
    entries = [
        client_entry("A" * 22, "Alpha", [(248.22, "am")]),
        client_entry("B" * 22, "Bravo", [(120.3, "fm")]),
    ]

    srs._handle_line(line({"MsgType": protocol.MESSAGE_TYPES["SYNC"], "Clients": entries}))

    roster = srs.clients()
    assert [c["Name"] for c in roster] == ["Alpha", "Bravo"]
    assert protocol.client_radios(roster[1]) == [(120.3, "fm")]


def test_update_keeps_existing_radios():
    srs = SrsClient("127.0.0.1", 1, name="bridge")
    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["SYNC"],
                "Clients": [client_entry("A" * 22, "Alpha", [(248.22, "am")])],
            }
        )
    )

    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["UPDATE"],
                "Client": {
                    "ClientGuid": "A" * 22,
                    "Name": "Alpha-2",
                    "Coalition": 1,
                    "RadioInfo": None,
                },
            }
        )
    )

    (entry,) = srs.clients()
    assert entry["Name"] == "Alpha-2"
    assert entry["Coalition"] == 1
    assert protocol.client_radios(entry) == [(248.22, "am")]


def test_radio_update_replaces_radios():
    srs = SrsClient("127.0.0.1", 1, name="bridge")
    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["SYNC"],
                "Clients": [client_entry("A" * 22, "Alpha", [(248.22, "am")])],
            }
        )
    )

    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["RADIO_UPDATE"],
                "Client": client_entry("A" * 22, "Alpha", [(120.3, "fm")]),
            }
        )
    )

    assert protocol.client_radios(srs.clients()[0]) == [(120.3, "fm")]


def test_disconnect_removes_client():
    srs = SrsClient("127.0.0.1", 1, name="bridge")
    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["SYNC"],
                "Clients": [
                    client_entry("A" * 22, "Alpha", [(248.22, "am")]),
                    client_entry("B" * 22, "Bravo", []),
                ],
            }
        )
    )

    srs._handle_line(
        line(
            {
                "MsgType": protocol.MESSAGE_TYPES["CLIENT_DISCONNECT"],
                "Client": {"ClientGuid": "A" * 22, "Name": "Alpha"},
            }
        )
    )

    assert [c["Name"] for c in srs.clients()] == ["Bravo"]
