"""SRS (SimpleRadio Standalone) の UDP 音声パケットと TCP 同期メッセージ。

形は DCS-SimpleRadioStandalone の `Common/Models/UDPVoicePacket.cs` と
`Common/Network/Client/TCPClientHandler.cs` に合わせてある。ここは純関数だけで、
ソケットもスレッドも持たない（テストしやすいように）。
"""

from __future__ import annotations

import base64
import json
import struct
import uuid
from dataclasses import dataclass

GUID_LEN = 22
HEADER_LEN = 6
FREQ_SEG_LEN = 10
# UnitId 4B + PacketId 8B + hops 1B + TransmissionGUID 22B + ClientGUID 22B
FIXED_LEN = 4 + 8 + 1 + GUID_LEN + GUID_LEN
MIN_FRAME_LEN = HEADER_LEN + FIXED_LEN
MAX_RADIOS = 11

# サーバ側 UpdaterChecker.MINIMUM_PROTOCOL_VERSION。これより古いと切られる。
PROTOCOL_VERSION = "1.9.0.0"

MODULATIONS = {
    "am": 0,
    "fm": 1,
    "intercom": 2,
    "disabled": 3,
    "havequick": 4,
    "satcom": 5,
    "mids": 6,
    "sincgars": 7,
}
MODULATION_NAMES = {value: key for key, value in MODULATIONS.items()}
COALITIONS = {"red": 1, "blue": 2}

# NetworkMessage.MessageType は C# の enum で、System.Text.Json は既定で**数値**で書き出す。
# 文字列で送るとサーバ側のデシリアライズが失敗して、メッセージが黙って捨てられる
# （クライアント一覧に出ない = SYNC が届いていない）。
MESSAGE_TYPES = {
    "UPDATE": 0,
    "PING": 1,
    "SYNC": 2,
    "RADIO_UPDATE": 3,
    "SERVER_SETTINGS": 4,
    "CLIENT_DISCONNECT": 5,
    "VERSION_MISMATCH": 6,
    "EXTERNAL_AWACS_MODE_PASSWORD": 7,
    "EXTERNAL_AWACS_MODE_DISCONNECT": 8,
    "GATEWAY_CLIENT_FULL_UPDATE": 9,
    "GATEWAY_CLIENT_METADATA_UPDATE": 10,
    "GATEWAY_CLIENT_DISCONNECT": 11,
}
MESSAGE_NAMES = {value: name for name, value in MESSAGE_TYPES.items()}


def message_name(raw: object) -> str:
    """サーバから来た MsgType（数値）を名前にする。文字列でもそのまま通す。"""
    if isinstance(raw, bool):
        return str(raw)
    if isinstance(raw, int):
        return MESSAGE_NAMES.get(raw, str(raw))
    if isinstance(raw, str):
        return raw
    return str(raw)


def new_guid() -> str:
    """SRS の GUID は 22 文字の ASCII。uuid4 を base64 にして詰め物を落とすと丁度 22。"""
    return base64.b64encode(uuid.uuid4().bytes).decode("ascii").rstrip("=")


@dataclass(frozen=True)
class VoiceFrame:
    frequencies: tuple[float, ...]
    modulations: tuple[int, ...]
    encryptions: tuple[int, ...]
    unit_id: int
    packet_id: int
    hops: int
    transmission_guid: str
    peer_guid: str
    audio: bytes

    @property
    def frequency_mhz(self) -> float:
        return self.frequencies[0] / 1e6 if self.frequencies else 0.0

    def modulation_name(self) -> str:
        first = self.modulations[0] if self.modulations else MODULATIONS["am"]
        return MODULATION_NAMES.get(first, str(first))


def decode_voice_frame(data: bytes) -> VoiceFrame | None:
    """UDP パケットを分解する。ping 応答・壊れたものは None。"""
    if len(data) <= GUID_LEN or len(data) < MIN_FRAME_LEN:
        return None

    total, audio_len, freq_len = struct.unpack_from("<HHH", data, 0)
    if freq_len % FREQ_SEG_LEN:
        return None
    if total < MIN_FRAME_LEN or total > len(data):
        return None
    if HEADER_LEN + audio_len + freq_len + FIXED_LEN > total:
        return None

    offset = HEADER_LEN
    audio = data[offset:offset + audio_len]
    offset += audio_len

    frequencies: list[float] = []
    modulations: list[int] = []
    encryptions: list[int] = []
    for _ in range(freq_len // FREQ_SEG_LEN):
        freq, modulation, encryption = struct.unpack_from("<dBB", data, offset)
        offset += FREQ_SEG_LEN
        frequencies.append(freq)
        modulations.append(modulation)
        encryptions.append(encryption)

    unit_id = struct.unpack_from("<I", data, offset)[0]
    packet_id = struct.unpack_from("<Q", data, offset + 4)[0]
    hops = data[offset + 12] if offset + 12 < total else 0

    return VoiceFrame(
        frequencies=tuple(frequencies),
        modulations=tuple(modulations),
        encryptions=tuple(encryptions),
        unit_id=unit_id,
        packet_id=packet_id,
        hops=hops,
        transmission_guid=data[total - GUID_LEN * 2:total - GUID_LEN].decode("ascii", "replace"),
        peer_guid=data[total - GUID_LEN:total].decode("ascii", "replace"),
        audio=audio,
    )


def encode_voice_frame(
    audio: bytes,
    frequencies: list[float],
    modulation: int = 0,
    encryption: int = 0,
    unit_id: int = 1,
    packet_id: int = 1,
    guid: str = "0" * GUID_LEN,
    transmission_guid: str | None = None,
    hops: int = 0,
) -> bytes:
    """テストと probe 用。frequencies は Hz。"""
    transmission_guid = transmission_guid or guid
    freq_part = b"".join(
        struct.pack("<dBB", float(freq), modulation, encryption) for freq in frequencies
    )
    total = HEADER_LEN + len(audio) + len(freq_part) + FIXED_LEN
    return b"".join(
        [
            struct.pack("<HHH", total, len(audio), len(freq_part)),
            audio,
            freq_part,
            struct.pack("<IQ", unit_id, packet_id),
            bytes([hops]),
            transmission_guid.encode("ascii"),
            guid.encode("ascii"),
        ]
    )


# ---- TCP 同期（1 行 1 JSON） -------------------------------------------------


def hz(freq_mhz: float) -> float:
    """MHz → Hz。SRS は double の Hz で持っている。"""
    return round(float(freq_mhz) * 1_000_000, 3)


def _radio(freq_mhz: float | None, modulation: str) -> dict:
    modulation_value = MODULATIONS[modulation]
    return {
        "enc": False,
        "encKey": 0,
        "freq": hz(freq_mhz) if freq_mhz is not None else 1.0,
        "modulation": modulation_value,
        "retransmit": False,
        "secFreq": 1.0,
        "Model": "srsbridge",
        "Name": "srsbridge",
    }


def build_client(
    name: str,
    guid: str,
    coalition: str,
    radios: list[dict],
) -> dict:
    return {
        "ClientGuid": guid,
        "Name": name,
        "Coalition": COALITIONS[coalition],
        "Seat": 0,
        "AllowRecord": True,
        "LatLngPosition": {"lat": 0.0, "lng": 0.0, "alt": 0.0},
        "RadioInfo": {
            "ambient": {"abType": "", "vol": 0.0},
            "iff": {},
            "radios": radios,
            "unit": "",
            "unitId": 0,
        },
    }


def build_radios(radios: list[tuple[float, str]]) -> list[dict]:
    """(MHz, mod) を先頭から詰めて、残りは DISABLED。必ず MAX_RADIOS 個。

    SRS の radio は「受信機の枠」でしかないので、ch1 が空なら ch2 が先頭に来ても構わない。
    変調は 1 枠ごとに違ってよい（AM と FM を同時に聞ける）。
    """
    if len(radios) > MAX_RADIOS:
        raise ValueError(f"radios は {MAX_RADIOS} 個まで")
    filled = [_radio(freq, mod) for freq, mod in radios]
    filled.extend(_radio(None, "disabled") for _ in range(MAX_RADIOS - len(filled)))
    return filled


def client_radios(client: dict) -> list[tuple[float, str]]:
    """クライアントの RadioInfo から、同調しているラジオだけを (MHz, 変調名) で返す。"""
    if not isinstance(client, dict):
        return []
    info = client.get("RadioInfo")
    radios = info.get("radios") if isinstance(info, dict) else None
    if not isinstance(radios, list):
        return []
    result: list[tuple[float, str]] = []
    for radio in radios:
        if not isinstance(radio, dict):
            continue
        modulation = radio.get("modulation")
        if modulation == MODULATIONS["disabled"]:
            continue
        try:
            freq_hz = float(radio.get("freq"))
        except (TypeError, ValueError):
            continue
        # SRS も 10 kHz 以下はラジオとして扱わない
        if freq_hz <= 10_000:
            continue
        result.append(
            (round(freq_hz / 1e6, 3), MODULATION_NAMES.get(modulation, str(modulation)))
        )
    return result


def _message(payload: dict) -> bytes:
    payload["MsgType"] = MESSAGE_TYPES[payload["MsgType"]]
    payload["Version"] = PROTOCOL_VERSION
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def build_sync(
    name: str, guid: str, coalition: str, radios: list[tuple[float, str]]
) -> bytes:
    return _message(
        {
            "MsgType": "SYNC",
            "Client": build_client(name, guid, coalition, build_radios(radios)),
        }
    )


def build_radio_update(
    name: str, guid: str, coalition: str, radios: list[tuple[float, str]]
) -> bytes:
    return _message(
        {
            "MsgType": "RADIO_UPDATE",
            "Client": build_client(name, guid, coalition, build_radios(radios)),
        }
    )


def build_ping() -> bytes:
    return _message({"MsgType": "PING"})


def build_eam_password(
    name: str,
    guid: str,
    coalition: str,
    radios: list[tuple[float, str]],
    password: str,
) -> bytes:
    return _message(
        {
            "MsgType": "EXTERNAL_AWACS_MODE_PASSWORD",
            "ExternalAWACSModePassword": password,
            "Client": build_client(name, guid, coalition, build_radios(radios)),
        }
    )
