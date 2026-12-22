"""SRS サーバに「聴くだけのクライアント」として繋ぐ。

本体クライアントと同じ手順：
  TCP で `SYNC` を送り、以後 1 行 1 JSON を読む。
  UDP はエフェメラルポートで 22 バイトの GUID を ping し、返事が来たら ready。
  22 バイトより長いものが音声フレーム。
サーバは idle で切ってくるので TCP の PING を 30 秒ごと、UDP の ping を 15 秒ごとに送る。
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Callable

from . import protocol

PING_TCP_SECONDS = 30.0
PING_UDP_SECONDS = 15.0
UDP_TIMEOUT_SECONDS = 42.0
BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)


class SrsClient:
    def __init__(
        self,
        host: str,
        port: int,
        name: str,
        coalition: str = "blue",
        radios: list[tuple[float, str]] | None = None,
        password: str | None = None,
        on_frame: Callable[[protocol.VoiceFrame], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        guid: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.name = name
        self.coalition = coalition
        self.password = password
        self.guid = guid or protocol.new_guid()
        self.on_frame = on_frame
        self.on_log = on_log or (lambda message: None)

        self._lock = threading.Lock()
        self._radios: list[tuple[float, str]] = list(radios or [])
        self._clients: dict[str, dict] = {}
        self._tcp: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._udp_thread: threading.Thread | None = None

        self.connected = False
        self.ready = False
        self.packets = 0
        self.last_audio: float | None = None
        self.last_error: str | None = None
        self.last_line: str | None = None

    # ---- 外から ------------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="srs-tcp", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        tcp = self._tcp
        if tcp is not None:
            try:
                tcp.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                tcp.close()
            except OSError:
                pass
        for thread in (self._thread, self._udp_thread):
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3.0)
        self.connected = False
        self.ready = False

    def radios(self) -> list[tuple[float, str]]:
        with self._lock:
            return list(self._radios)

    def set_radios(self, radios: list[tuple[float, str]]) -> None:
        with self._lock:
            self._radios = list(radios)
            current = list(self._radios)
        self._send(
            protocol.build_radio_update(self.name, self.guid, self.coalition, current)
        )
        self.on_log(f"周波数を {', '.join(f'{freq:.3f} {mod.upper()}' for freq, mod in current) or '(なし)'} に変えた")

    def clients(self) -> list[dict]:
        with self._lock:
            return list(self._clients.values())

    def _apply_roster(self, msg_type: str, message: dict) -> None:
        """SYNC / RADIO_UPDATE / UPDATE / CLIENT_DISCONNECT でクライアント一覧を保つ。"""
        if msg_type == "SYNC":
            clients = message.get("Clients")
            if isinstance(clients, list):
                with self._lock:
                    self._clients = {
                        entry["ClientGuid"]: dict(entry)
                        for entry in clients
                        if isinstance(entry, dict) and entry.get("ClientGuid")
                    }
            return
        if msg_type == "CLIENT_DISCONNECT":
            client = message.get("Client")
            guid = client.get("ClientGuid") if isinstance(client, dict) else None
            if guid:
                with self._lock:
                    self._clients.pop(guid, None)
            return
        if msg_type not in ("RADIO_UPDATE", "UPDATE"):
            return
        client = message.get("Client")
        if not isinstance(client, dict):
            return
        guid = client.get("ClientGuid")
        if not guid:
            return
        with self._lock:
            existing = self._clients.get(guid) or {}
            merged = dict(existing)
            for key, value in client.items():
                if value is None:
                    continue  # UPDATE の RadioInfo: null で既存のラジオを消さない
                merged[key] = value
            self._clients[guid] = merged

    def snapshot(self) -> dict:
        radios = self.radios()
        return {
            "host": self.host,
            "port": self.port,
            "name": self.name,
            "coalition": self.coalition,
            "radios": radios,
            "connected": self.connected,
            "ready": self.ready,
            "packets": self.packets,
            "last_audio": self.last_audio,
            "error": self.last_error,
            "last_line": self.last_line,
        }

    # ---- TCP ---------------------------------------------------------------

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                self._serve()
                attempt = 0
            except Exception as exc:  # 接続は何度でも作り直す
                if not self._stop.is_set():  # 自分で止めたときはエラーにしない
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self.on_log(f"SRS との接続が切れた（{self.last_error}）")
            finally:
                self.connected = False
                self.ready = False
            if self._stop.is_set():
                break
            delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            attempt += 1
            self.on_log(f"{delay:.0f} 秒後に繋ぎ直す")
            if self._stop.wait(delay):
                break

    def _serve(self) -> None:
        radios = self.radios()
        tcp = socket.create_connection((self.host, self.port), timeout=10.0)
        self._tcp = tcp
        tcp.settimeout(1.0)
        try:
            tcp.sendall(protocol.build_sync(self.name, self.guid, self.coalition, radios))
            self.connected = True
            self.last_error = None
            self.on_log(f"{self.host}:{self.port} に SYNC を送った（{self.name}）")

            self._udp_thread = threading.Thread(target=self._udp_loop, name="srs-udp", daemon=True)
            self._udp_thread.start()

            buffer = b""
            next_ping = time.monotonic() + PING_TCP_SECONDS
            while not self._stop.is_set():
                if time.monotonic() >= next_ping:
                    tcp.sendall(protocol.build_ping())
                    next_ping = time.monotonic() + PING_TCP_SECONDS
                try:
                    chunk = tcp.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError("サーバに切られた")
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self._handle_line(line.decode("utf-8", "replace"))
        finally:
            self._tcp = None
            try:
                tcp.close()
            except OSError:
                pass

    def _send(self, payload: bytes) -> bool:
        tcp = self._tcp
        if tcp is None:
            return False
        try:
            tcp.sendall(payload)
            return True
        except OSError as exc:
            self.last_error = f"送れなかった: {exc}"
            return False

    def _handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        self.last_line = line[:200]
        try:
            import json

            message = json.loads(line)
        except ValueError:
            return

        msg_type = protocol.message_name(message.get("MsgType"))
        self._apply_roster(msg_type, message)
        settings = message.get("ServerSettings")
        if isinstance(settings, dict) and str(settings.get("EXTERNAL_AWACS_MODE", "")).lower() == "true":
            if self.password:
                self._send(
                    protocol.build_eam_password(
                        self.name, self.guid, self.coalition, self.radios(), self.password
                    )
                )
                self.on_log("EAM のパスワードを送った")
            else:
                self.on_log("サーバが EAM 有効。パスワード未設定なので coalition は効かない")

        if msg_type == "VERSION_MISMATCH":
            self.last_error = "サーバとバージョンが合わない"
            raise ConnectionError(self.last_error)
        if msg_type == "EXTERNAL_AWACS_MODE_PASSWORD":
            client = message.get("Client") or {}
            coalition = client.get("Coalition")
            if coalition:
                self.on_log(f"EAM 認証 OK（coalition={coalition}）")
            else:
                self.on_log("EAM 認証に失敗した（パスワード違い？）")

    # ---- UDP ---------------------------------------------------------------

    def _udp_loop(self) -> None:
        guid_bytes = self.guid.encode("ascii")
        while not self._stop.is_set():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1.0)
            try:
                sock.connect((self.host, self.port))
                last_rx = time.monotonic()
                next_ping = 0.0
                while not self._stop.is_set():
                    now = time.monotonic()
                    if now >= next_ping:
                        try:
                            sock.send(guid_bytes)
                        except OSError:
                            break
                        next_ping = now + PING_UDP_SECONDS
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        if time.monotonic() - last_rx > UDP_TIMEOUT_SECONDS:
                            self.on_log("音声が来ないので VoIP を張り直す")
                            break
                        continue
                    except OSError:
                        break
                    last_rx = time.monotonic()
                    if len(data) == protocol.GUID_LEN:
                        if not self.ready:
                            self.ready = True
                            self.on_log("VoIP が繋がった")
                        continue
                    self._dispatch(data)
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
                self.ready = False
            if self._stop.wait(1.0):
                break

    def _dispatch(self, data: bytes) -> None:
        frame = protocol.decode_voice_frame(data)
        if frame is None or not frame.audio:
            return
        self.packets += 1
        self.last_audio = time.time()
        handler = self.on_frame
        if handler is not None:
            handler(frame)
