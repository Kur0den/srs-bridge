"""SrsClient を、その場で作った偽 SRS サーバに繋いで確かめる。

本物のサーバが無くても、SYNC → UDP ping → 音声フレーム の順番が通るかは見られる。
"""

from __future__ import annotations

import json
import socket
import threading
import time

from srs.client import SrsClient
from srs.protocol import GUID_LEN, encode_voice_frame


class FakeSrs:
    def __init__(self) -> None:
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen(1)
        self.tcp.settimeout(5.0)
        self.port = self.tcp.getsockname()[1]

        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", self.port))
        self.udp.settimeout(5.0)

        self.sync: dict | None = None
        self.client_addr = None
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(target=self._tcp_loop, daemon=True),
            threading.Thread(target=self._udp_loop, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _tcp_loop(self) -> None:
        try:
            conn, _ = self.tcp.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(0.5)
            buffer = b""
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    message = json.loads(line)
                    if self.sync is None:
                        self.sync = message
                        # 本物のサーバと同じく MsgType は数値（2 = SYNC）
                        reply = {
                            "MsgType": 2,
                            "Version": "3.0.0.0",
                            "ServerSettings": {"EXTERNAL_AWACS_MODE": "False"},
                        }
                        conn.sendall((json.dumps(reply) + "\n").encode())

    def _udp_loop(self) -> None:
        try:
            data, addr = self.udp.recvfrom(2048)
        except OSError:
            return
        if len(data) != GUID_LEN:
            return
        self.client_addr = addr
        self.udp.sendto(data, addr)  # ping 応答（22 バイト）
        for index in range(2):
            frame = encode_voice_frame(
                b"\x11\x22\x33" * (index + 1), [248_220_000.0], packet_id=index
            )
            self.udp.sendto(frame, addr)

    def close(self) -> None:
        self._stop.set()
        for sock in (self.tcp, self.udp):
            try:
                sock.close()
            except OSError:
                pass


def test_connects_and_receives_frames():
    server = FakeSrs()
    frames = []
    client = SrsClient(
        "127.0.0.1",
        server.port,
        name="test-bridge",
        coalition="blue",
        radios=[(248.22, "am")],
        on_frame=frames.append,
        on_log=lambda message: None,
    )
    try:
        client.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(frames) < 2:
            time.sleep(0.05)
        snap = client.snapshot()
    finally:
        client.stop()
        server.close()

    assert server.sync is not None
    assert server.sync["MsgType"] == 2  # 数値で送れている（文字列だとサーバが捨てる）
    assert server.sync["Client"]["RadioInfo"]["radios"][0]["freq"] == 248_220_000.0
    assert snap["connected"] is True
    assert snap["ready"] is True
    assert [frame.packet_id for frame in frames] == [0, 1]


def test_stop_is_clean():
    client = SrsClient("127.0.0.1", 1, name="nobody", radios=[(248.22, "am")])
    client.start()
    client.stop()

    assert client.snapshot()["connected"] is False
