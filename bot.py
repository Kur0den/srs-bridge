"""SRS の音声を Discord の VC に流すボット。

Discord 側は「指示を受けて VC に入る・抜ける」だけ。SRS 側の受信は `srs.client` が
別スレッドで回し、デコードした PCM を `srs.audio.Mixer` に積む。
AudioSource.read() は Discord の音声スレッドから呼ばれるので、Mixer の中でロックする。

周波数は ch1 / ch2 の 2 枠で持つ。枠ごとに AM/FM を選べる（片方だけでもよい）。
"""

from __future__ import annotations

import asyncio
import faulthandler
import json
import logging
import math
import os
import sys
import threading
import time
import traceback
from array import array
from pathlib import Path

import discord
from discord import app_commands

from srs import protocol
from srs.audio import Mixer, OpusError, OpusStream
from srs.client import SrsClient
from srs.presets import VALID_MODS, PresetError, load_presets

ROOT = Path(__file__).resolve().parent

SLOTS = 2
Radio = tuple[float, str]
# VC 接続の待ち。既定は 60 秒で、そのあいだ gateway が無言だと TimeoutError になる。
VOICE_TIMEOUT = 20.0
# 監視ログの間隔
WATCHDOG_SECONDS = 5.0
# 起動ログに出るビルド印（どのイメージが動いてるか分かるように）
BUILD = "davefix2"


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(ROOT / ".env")

STATE_PATH = Path(os.environ.get("SRS_STATE") or ROOT / "data" / "state.json")
PRESETS_PATH = Path(os.environ.get("SRS_PRESETS") or ROOT / "presets.yaml")


def _id(name: str) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value.isdigit() else 0


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


TOKEN = os.environ.get("DISCORD_TOKEN", "")
GUILD = _id("GUILD_ID") or _id("SRS_GUILD")
NAME = os.environ.get("SRS_NAME", "").strip() or "SRS-BridgeChan"
DEFAULT_PRESET = os.environ.get("SRS_DEFAULT_PRESET", "").strip()
GAIN_DB = _float("SRS_GAIN_DB", 6.0)
CEILING = _float("SRS_CEILING", 0.708)
# 既定は deafen（受信を切る）。DAVE のグループから外される環境があるので切替できるようにする。
SELF_DEAF = os.environ.get("SRS_SELF_DEAF", "1").strip().lower() not in {"0", "false", "no"}
# 音のエフェクト: off（素）/ band（帯域制限）/ srs（SRS の受信側 + ノイズ）
FX_MODES = ("off", "band", "srs")
FX = os.environ.get("SRS_FX", "srs").strip().lower()
if FX not in FX_MODES:
    FX = "srs"
FX_LABELS = {
    "off": "off（素の声）",
    "band": "band（270〜4500 Hz のバンドパス）",
    "srs": "srs（バンドパス + 圧縮）",
}

# Embed の色（Discord の標準色）
COLORS = {
    "info": 0x5865F2,
    "ok": 0x57F287,
    "error": 0xED4245,
}


def make_embed(title: str, description: str = "", kind: str = "info") -> discord.Embed:
    """コマンドの返事を 1 つの Embed にまとめる。"""
    return discord.Embed(title=title, description=description or None, color=COLORS[kind])


def load_state() -> dict:
    if not STATE_PATH.is_file():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def slots_from_state(state: dict) -> list[Radio | None] | None:
    """state.json の radios を 2 枠に戻す。形が変なら None（プリセット既定を使う）。"""
    raw = state.get("radios")
    if not isinstance(raw, list):
        return None
    slots: list[Radio | None] = [None] * SLOTS
    for index, item in enumerate(raw[:SLOTS]):
        if not isinstance(item, list) or len(item) != 2:
            continue
        try:
            slots[index] = (float(item[0]), str(item[1]))
        except (TypeError, ValueError):
            return None
    return slots


def radio_label(radio: Radio) -> str:
    freq, mod = radio
    return f"{freq:.3f} {mod.upper()}"


def radios_label(radios: list[Radio]) -> str:
    return " / ".join(radio_label(radio) for radio in radios) or "なし"


def who_lines(clients: list[dict], exclude_guid: str = "") -> list[str]:
    """クライアント一覧を「周波数ごとに誰がいるか」の行にする。"""
    by_radio: dict[tuple[float, str], list[str]] = {}
    for client in clients:
        if client.get("ClientGuid") == exclude_guid:
            continue
        name = str(client.get("Name") or "?")
        for radio in protocol.client_radios(client):
            names = by_radio.setdefault(radio, [])
            if name not in names:
                names.append(name)
    return [
        f"{freq:.3f} {mod.upper()} — {', '.join(names)}"
        for (freq, mod), names in sorted(by_radio.items())
    ]


def test_tone(seconds: float = 1.0, freq: int = 1000, amplitude: int = 6000) -> bytes:
    """確認用のサイン波（48 kHz モノラル s16le）。"""
    total = int(48000 * seconds)
    samples = array(
        "h",
        (int(amplitude * math.sin(2 * math.pi * freq * index / 48000)) for index in range(total)),
    )
    return samples.tobytes()


# discord.py は「まだ読み込んでない」だけでも is_loaded() が False になる。
# 実際に読み込めるか試し、find_library が外したときは既知のパスを順に試す。
OPUS_CANDIDATES = (
    "libopus.so.0",
    "libopus.so",
    "/usr/lib/x86_64-linux-gnu/libopus.so.0",
    "/lib/x86_64-linux-gnu/libopus.so.0",
    "/usr/lib/aarch64-linux-gnu/libopus.so.0",
    "/usr/local/lib/libopus.so.0",
)


def ensure_opus() -> str | None:
    """libopus を読み込む。読めたら手がかり、駄目なら None。"""
    opus = discord.opus
    if opus.is_loaded():
        return "loaded"
    try:
        opus._OpusStruct.get_opus_version()  # noqa: SLF001  ここで既定の探索が走る
        return "find_library"
    except Exception:
        pass

    extra = os.environ.get("OPUS_LIB", "").strip()
    for candidate in ((extra,) + OPUS_CANDIDATES):
        if not candidate:
            continue
        try:
            opus.load_opus(candidate)
            return candidate
        except Exception:
            continue
    return None


def patch_dave_transitions() -> None:
    """discord.py 2.7.1 が DAVE の prepare/execute をセッションへ通知しないのを直す。

    davey の仕様では、`process_welcome`/`process_commit` のあとに
    `prepare_transition(transition_id, protocol_version)` を呼び、op 22（execute）で
    `execute_transition(transition_id)` を呼ぶ必要がある。
    discord.py は「今は v1 しかないから」と両方とも呼んでいないので、
    `session.ready` が False のままになり、`can_encrypt` も False になって
    **平文**が送られる（DAVE のチャンネルでは誰にも届かない）。
    """
    from discord.gateway import DiscordVoiceWebSocket  # noqa: PLC0415
    from discord.voice_state import VoiceConnectionState  # noqa: PLC0415

    if getattr(DiscordVoiceWebSocket.send_transition_ready, "_srs_patched", False):
        return

    original_ready = DiscordVoiceWebSocket.send_transition_ready

    async def send_transition_ready(self, transition_id: int):  # noqa: ANN001
        state = getattr(self, "_connection", None)
        session = getattr(state, "dave_session", None) if state is not None else None
        if session is not None and transition_id:
            try:
                session.prepare_transition(transition_id, state.dave_protocol_version)
            except Exception as exc:
                print(f"[vc] dave prepare_transition({transition_id}) 失敗: {exc}", file=sys.stderr, flush=True)
        await original_ready(self, transition_id)

    send_transition_ready._srs_patched = True  # type: ignore[attr-defined]
    DiscordVoiceWebSocket.send_transition_ready = send_transition_ready  # type: ignore[assignment]

    original_execute = VoiceConnectionState._execute_transition  # noqa: SLF001

    async def _execute_transition(self, transition_id: int):  # noqa: ANN001
        await original_execute(self, transition_id)
        session = getattr(self, "dave_session", None)
        if session is None:
            return
        try:
            executed = session.execute_transition(transition_id)
            print(
                f"[vc] dave execute_transition({transition_id}) -> {executed} "
                f"ready={getattr(session, 'ready', '?')} can_encrypt={getattr(session, 'can_encrypt', '?')} "
                f"epoch={getattr(session, 'epoch', '?')} status={getattr(session, 'status', '?')}",
                flush=True,
            )
        except Exception as exc:
            print(f"[vc] dave execute_transition({transition_id}) 失敗: {exc}", file=sys.stderr, flush=True)

    _execute_transition._srs_patched = True  # type: ignore[attr-defined]
    VoiceConnectionState._execute_transition = _execute_transition  # type: ignore[assignment]


def dave_status() -> str:
    """DAVE（音声の E2EE）が使えるか。使えないと音は Discord に届かない。"""
    try:
        import davey  # noqa: PLC0415

        version = getattr(davey, "__version__", "?")
        return f"davey {version}"
    except Exception as exc:  # pragma: no cover - 環境依存
        return f"なし ({type(exc).__name__}: {exc})"


def _latency_text(voice) -> str:
    latency = getattr(voice, "latency", 0.0)
    if isinstance(latency, (int, float)) and math.isfinite(latency):
        return f"{latency * 1000:.0f}ms"
    return "inf"


class VoiceJoinError(RuntimeError):
    """VC に入れなかった（兄さんに読ませる理由つき）。"""


class RadioAudioSource(discord.AudioSource):
    """Mixer から 20 ms ずつ引くだけ。終わらない（VC に居る間は回し続ける）。"""

    def __init__(self, mixer: Mixer) -> None:
        self.mixer = mixer
        self.reads = 0
        self.errors = 0
        self._last_error_log = 0.0

    def read(self) -> bytes:
        self.reads += 1
        try:
            return self.mixer.read()
        except Exception:
            # 毎フレーム（50 回/秒）トレースバックを出すとログが埋まるので間引く
            self.errors += 1
            now = time.monotonic()
            if self.errors <= 3 or now - self._last_error_log > 5.0:
                self._last_error_log = now
                print(f"[audio] 読み出しで失敗（{self.errors} 回目）", file=sys.stderr)
                traceback.print_exc()
            return bytes(3840)

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.mixer.clear()


class SrsBridge(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.voice_states = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        self.state = load_state()
        fx = self.state.get("fx") or FX
        if fx not in FX_MODES:
            fx = FX
        self.mixer = Mixer(gain_db=GAIN_DB, ceiling=CEILING, fx=fx)
        self.decoder: OpusStream | None = None
        self.srs: SrsClient | None = None
        self.voice: discord.VoiceClient | None = None
        self.source: RadioAudioSource | None = None
        self.slots: list[Radio | None] = slots_from_state(self.state) or [None] * SLOTS
        self.audio_frames = 0
        self._packets_sent = 0
        self._packet_errors = 0
        self._logged: dict[str, float] = {}
        self._loop_tick = time.monotonic()
        self._restarting = False
        self._register_commands()

    # ---- 起動 ----------------------------------------------------------

    async def setup_hook(self) -> None:
        self._watch = asyncio.create_task(self._watchdog())
        threading.Thread(target=self._watchdog_thread, name="watchdog", daemon=True).start()
        if GUILD:
            guild = discord.Object(id=GUILD)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def on_ready(self) -> None:
        print(f"login: {self.user} ({self.user.id})")
        preset = self.state.get("preset") or DEFAULT_PRESET
        if preset:
            try:
                self._connect_preset(preset)
            except Exception:
                traceback.print_exc()

    # ---- SRS -----------------------------------------------------------

    async def _watchdog(self) -> None:
        """0.5 秒ごとにループが回ってる印を付ける。

        実際の出力は別スレッドの監視（`_watchdog_thread`）がやる。
        ループが詰まると、こちらが止まるので「詰まった」と分かる。
        """
        while True:
            self._loop_tick = time.monotonic()
            await asyncio.sleep(0.5)

    def _watchdog_thread(self) -> None:
        while True:
            time.sleep(WATCHDOG_SECONDS)
            try:
                self._watchdog_report()
            except Exception:
                # 監視が死ぬと何も見えなくなるので、絶対に落とさない
                traceback.print_exc()

    def _watchdog_report(self) -> None:
        source = self.source
        voice = self.voice
        line = (
            f"[audio] loop={time.monotonic() - self._loop_tick:.1f}s ago "
            f"read={source.reads if source else 0} errors={source.errors if source else 0} "
            f"peak_max={self.mixer.take_peak()} frames={self.audio_frames} "
            f"local={self.mixer.local_pending()} keys={self.mixer.keys()}"
        )
        if voice is not None:
            line += f" vc={'on' if voice.is_connected() else 'off'} lat={_latency_text(voice)}"
            player = getattr(voice, "_player", None)
            if player is not None:
                error = getattr(player, "_current_error", None)
                line += (
                    f" playing={voice.is_playing()} loops={getattr(player, 'loops', 0)}"
                    f" err={type(error).__name__ if error else '-'}"
                )
            line += f" sent={self._packets_sent} udp_err={self._packet_errors}"
            state = getattr(voice, "_connection", None)
            if state is not None:
                line += (
                    f" dave={getattr(state, 'dave_protocol_version', 0)}"
                    f"/{'ready' if getattr(state, 'can_encrypt', False) else 'wait'}"
                )
        print(line, flush=True)

    def _radios(self) -> list[Radio]:
        """空の枠は詰める。SRS の radio は「受信機の枠」なので順番は問わない。"""
        return [radio for radio in self.slots if radio is not None]

    def _ensure_decoder(self) -> bool:
        if self.decoder is not None:
            return True
        try:
            self.decoder = OpusStream()
            return True
        except OpusError as exc:
            print(f"libopus が無い: {exc}", file=sys.stderr)
            return False

    def _log_throttled(self, key: str, message: str, every: float = 5.0) -> None:
        now = time.monotonic()
        if now - self._logged.get(key, 0.0) < every:
            return
        self._logged[key] = now
        print(f"[srs] {message}")

    def _on_frame(self, frame) -> None:
        decoder = self.decoder
        if decoder is None or not frame.audio:
            return
        try:
            pcm = decoder.decode(frame.audio)
        except OpusError as exc:
            self._log_throttled("decode", f"デコードできない: {exc}")
            return
        tuned = self.mixer.keys()
        matched = False
        for frame_freq in frame.frequencies:
            frame_mhz = frame_freq / 1e6
            for configured in tuned:
                if abs(frame_mhz - configured) < 0.001:
                    self.mixer.push(configured, pcm)
                    matched = True
        if not matched:
            incoming = ", ".join(f"{freq / 1e6:.3f}" for freq in frame.frequencies) or "?"
            listening = ", ".join(f"{freq:.3f}" for freq in tuned) or "なし"
            self._log_throttled("unmatched", f"周波数が合わないので捨てた: {incoming}（聞いてるのは {listening}）")
            return
        self.audio_frames += 1
        if self.audio_frames == 1:
            print(f"[srs] 音声が届いた: {frame.frequency_mhz:.3f} {frame.modulation_name()}")

    def _sync_output(self) -> None:
        radios = self._radios()
        self.mixer.sync_keys([freq for freq, _ in radios])
        if self.srs is not None:
            try:
                self.srs.set_radios(radios)
            except Exception:
                traceback.print_exc()
        self.state["radios"] = [list(radio) if radio else None for radio in self.slots]
        self._save_state()

    def _connect_preset(self, preset_name: str) -> str:
        if not self._ensure_decoder():
            raise RuntimeError("libopus（libopus0）が見つからない")
        presets = load_presets(PRESETS_PATH)
        preset = presets.get(preset_name)
        if preset is None:
            raise KeyError(preset_name)

        if self.srs is not None:
            self.srs.stop()
            self.srs = None

        # 保存してある周波数がプリセットと違っていても、そのまま使う（/tune の結果を尊重）。
        if not self._radios():
            self.slots = [tuple(radio) for radio in preset.radios[:SLOTS]]
            self.slots += [None] * (SLOTS - len(self.slots))

        radios = self._radios()
        self.mixer.clear()
        client = SrsClient(
            host=preset.host,
            port=preset.port,
            name=NAME,
            coalition=preset.coalition,
            radios=radios,
            password=preset.password,
            on_frame=self._on_frame,
            on_log=lambda message: print(f"[srs] {message}"),
        )
        client.start()
        self.srs = client

        self.mixer.sync_keys([freq for freq, _ in radios])
        self.state["preset"] = preset.name
        self._save_state()
        return f"{preset.name}（{preset.host}:{preset.port}）に繋いだ。{radios_label(radios)}"

    def _save_state(self) -> None:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = dict(self.state)
        if self.voice is not None and self.voice.channel is not None:
            data["voice_channel"] = self.voice.channel.id
        STATE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ---- VC ------------------------------------------------------------

    async def _clear_stale_voice(self, guild) -> None:
        """Discord 側に残った voice state を消す。

        コンテナを作り直すと、Discord はまだボットが VC に居ると思っていることがある。
        同じチャンネル・同じ設定で入り直すと「状態が変わっていない」ので
        VOICE_STATE_UPDATE が来ず、connect が TimeoutError で死ぬ。
        """
        existing = guild.voice_client
        if existing is not None:
            try:
                await existing.disconnect(force=True)
            except Exception:
                traceback.print_exc()
            self.voice = None
            await asyncio.sleep(0.3)
            return

        me = guild.me
        if me is not None and me.voice is not None:
            try:
                await guild.change_voice_state(channel=None)
            except Exception:
                traceback.print_exc()
            self.voice = None
            await asyncio.sleep(0.75)

    def _watch_udp_send(self) -> None:
        """UDP 送信の成否を数える。

        discord.py は send_audio_packet で OSError を握りつぶして debug ログだけ残すので、
        ログを出さない設定だと「送れてるように見えて実は捨ててる」が分からない。
        """
        self._packets_sent = 0
        self._packet_errors = 0
        voice = self.voice
        state = getattr(voice, "_connection", None)
        if state is None or not hasattr(state, "send_packet"):
            return
        original = state.send_packet

        def send_packet(packet, _original=original):
            try:
                _original(packet)
            except OSError as exc:
                self._packet_errors += 1
                if self._packet_errors <= 5:
                    print(f"[vc] UDP 送信に失敗: {exc}", file=sys.stderr, flush=True)
                raise
            self._packets_sent += 1

        state.send_packet = send_packet

    def _on_play_error(self, error: Exception | None) -> None:
        """VoiceClient.play(after=...) は再生が止まったときだけ呼ばれる。

        UDP 送信の失敗や DAVE の NotReady はここに来るので、黙らせずに立て直す。
        """
        if error is None:
            return
        print(f"[vc] 再生が止まった: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        self._schedule_restart()

    def _schedule_restart(self) -> None:
        """再生が死んだら、DAVE が整うのを待って自動でやり直す。"""
        loop = self.loop
        if loop is None or not loop.is_running():
            return
        if self._restarting:
            return
        self._restarting = True
        asyncio.run_coroutine_threadsafe(self._restart_playback(), loop)

    async def _restart_playback(self) -> None:
        try:
            for delay in (1.0, 2.0, 5.0, 10.0, 30.0):
                await asyncio.sleep(delay)
                voice = self.voice
                if voice is None or not voice.is_connected():
                    return
                if voice.is_playing():
                    return  # 誰かがもう鳴らしてる
                if not await self._wait_for_dave(timeout=5.0):
                    self._log_throttled("dave_wait", "DAVE の鍵がまだ。待ってやり直す")
                    continue
                self.source = RadioAudioSource(self.mixer)
                voice.play(self.source, after=self._on_play_error)
                print("[vc] 再生をやり直した", flush=True)
                return
            print("[vc] 自動のやり直しは諦めた（/join し直して）", file=sys.stderr, flush=True)
        finally:
            self._restarting = False

    async def _wait_for_dave(self, timeout: float = 15.0) -> bool:
        """DAVE（E2EE）が ready になるまで待つ。

        ready じゃないまま `play` すると discord.py は**平文**で送る。
        DAVE のチャンネルは MLS で暗号化された音しか通さないので、平文は捨てられて
        誰にも聞こえない（Discord 上は発話中に見える）。
        """
        voice = self.voice
        state = getattr(voice, "_connection", None) if voice is not None else None
        if state is None or getattr(state, "dave_protocol_version", 0) == 0:
            return True  # DAVE 無しのチャンネル

        def encryptable() -> bool:
            session = getattr(state, "dave_session", None)
            # discord 側の can_encrypt は session.ready しか見ない。davey が鍵を持つかも見る。
            return bool(getattr(state, "can_encrypt", False)) and bool(
                getattr(session, "can_encrypt", True)
            )

        if encryptable():
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if encryptable():
                return True
            await asyncio.sleep(0.2)
        return False

    async def _join_voice(self, target) -> None:
        guild = target.guild
        me = guild.me
        if me is not None:
            permissions = target.permissions_for(me)
            if not permissions.connect:
                raise VoiceJoinError("その VC に入る Connect 権限がないの")
            if not permissions.speak:
                raise VoiceJoinError("Speak 権限がないと音が出せないの")

        await self._clear_stale_voice(guild)

        last: Exception | None = None
        for _ in range(2):
            try:
                self.voice = await target.connect(self_deaf=SELF_DEAF, timeout=VOICE_TIMEOUT)
                break
            except (asyncio.TimeoutError, discord.ClientException) as exc:
                last = exc
                traceback.print_exc()
                if self.voice is not None:
                    try:
                        await self.voice.disconnect(force=True)
                    except Exception:
                        pass
                    self.voice = None
                await asyncio.sleep(1.5)
        if self.voice is None or not self.voice.is_connected():
            raise VoiceJoinError(
                f"VC に入れなかった（{type(last).__name__ if last else '不明'}）。"
                "Connect/Speak 権限、VC が満員でないか、同じボットが別のところから入っていないかを見て"
            )

        if self.voice.is_playing():
            self.voice.stop()

        dave_ready = await self._wait_for_dave()
        if not dave_ready:
            print(
                "[vc] DAVE が ready にならない。このまま流すと誰にも聞こえない",
                file=sys.stderr,
                flush=True,
            )

        self.source = RadioAudioSource(self.mixer)
        self.voice.play(self.source, after=self._on_play_error)
        self._watch_udp_send()
        self._save_state()

        state = getattr(self.voice, "_connection", None)
        if state is not None:
            print(
                f"[vc] dave protocol={getattr(state, 'dave_protocol_version', 0)} "
                f"session={'on' if getattr(state, 'dave_session', None) is not None else 'none'} "
                f"ready={getattr(state, 'can_encrypt', False)}",
                flush=True,
            )

    # ---- コマンド ------------------------------------------------------

    def _register_commands(self) -> None:
        tree = self.tree

        @tree.command(name="presets", description="接続先のプリセットを出す")
        async def presets(interaction: discord.Interaction):
            try:
                loaded = load_presets(PRESETS_PATH)
            except PresetError as exc:
                await interaction.response.send_message(
                    embed=make_embed("プリセット", f"presets.yaml が読めない: {exc}", "error"),
                    ephemeral=True,
                )
                return
            if not loaded:
                await interaction.response.send_message(
                    embed=make_embed("プリセット", "プリセットが空なの", "error"), ephemeral=True
                )
                return
            current = self.state.get("preset")
            lines = []
            for preset in loaded.values():
                mark = "▶" if preset.name == current else "・"
                lines.append(
                    f"{mark} **{preset.name}** — {preset.host}:{preset.port} / {preset.freq_label} / {preset.coalition}"
                )
            await interaction.response.send_message(
                embed=make_embed("プリセット", "\n".join(lines)[:1900]), ephemeral=True
            )

        @tree.command(name="connect", description="プリセットに繋ぐ")
        @app_commands.describe(preset="presets.yaml の名前")
        async def connect(interaction: discord.Interaction, preset: str):
            await interaction.response.defer()
            try:
                message = self._connect_preset(preset)
            except KeyError:
                await interaction.followup.send(
                    embed=make_embed("接続", f"その名前のプリセットは無いの: {preset}", "error")
                )
                return
            except PresetError as exc:
                await interaction.followup.send(
                    embed=make_embed("接続", f"presets.yaml が読めない: {exc}", "error")
                )
                return
            except Exception as exc:
                traceback.print_exc()
                await interaction.followup.send(
                    embed=make_embed("接続", f"繋げなかった: {type(exc).__name__}: {exc}", "error")
                )
                return
            await interaction.followup.send(embed=make_embed("接続", message, "ok"))

        @tree.command(name="disconnect", description="SRS から切る（VC には残る）")
        async def disconnect(interaction: discord.Interaction):
            if self.srs is None:
                await interaction.response.send_message(
                    embed=make_embed("切断", "繋がってないの", "error"), ephemeral=True
                )
                return
            self.srs.stop()
            self.srs = None
            self.mixer.clear()
            self.state.pop("preset", None)
            self._save_state()
            await interaction.response.send_message(embed=make_embed("切断", "SRS から切った", "ok"))

        @tree.command(name="join", description="VC に入って SRS の音を流す")
        @app_commands.describe(channel="入る VC（省略すると実行者と同じ）")
        async def join(interaction: discord.Interaction, channel: discord.VoiceChannel | None = None):
            # VC への接続は 3 秒を超えることがあるので、先に受付だけ返す
            await interaction.response.defer()
            target = channel
            if target is None and interaction.user.voice:
                target = interaction.user.voice.channel
            if target is None:
                await interaction.followup.send(
                    embed=make_embed("VC 参加", "先に VC に入ってね", "error"), ephemeral=True
                )
                return
            try:
                await self._join_voice(target)
            except VoiceJoinError as exc:
                await interaction.followup.send(
                    embed=make_embed("VC 参加", str(exc), "error"), ephemeral=True
                )
                return
            except Exception as exc:
                traceback.print_exc()
                await interaction.followup.send(
                    embed=make_embed("VC 参加", f"VC に入れなかった: {type(exc).__name__}: {exc}", "error"),
                    ephemeral=True,
                )
                return

            if self.srs is not None and self.srs.connected:
                detail = f"SRS: {radios_label(self._radios())}"
            else:
                detail = "SRS はまだ繋がってない（/connect してね）"
            await interaction.followup.send(
                embed=make_embed("VC 参加", f"{target.name} に入った。{detail}", "ok")
            )

        @tree.command(name="leave", description="VC から抜ける")
        async def leave(interaction: discord.Interaction):
            await interaction.response.defer()
            if self.voice and self.voice.is_connected():
                await self.voice.disconnect()
                self.voice = None
                self.mixer.clear()
                self._save_state()
                await interaction.followup.send(embed=make_embed("VC 退出", "抜けた", "ok"))
            else:
                await interaction.followup.send(
                    embed=make_embed("VC 退出", "まだ居ないの", "error"), ephemeral=True
                )

        @tree.command(name="test", description="確認音を 1 秒鳴らして、届いたところまで見る")
        async def play_test_tone(interaction: discord.Interaction):
            if not (self.voice and self.voice.is_connected()):
                await interaction.response.send_message(
                    embed=make_embed("確認音", "先に /join してね", "error"), ephemeral=True
                )
                return
            await interaction.response.defer()
            self.mixer.take_peak()  # ここから測る
            self.mixer.push_local(test_tone())
            before = self.source.reads if self.source else 0
            await asyncio.sleep(2.2)
            reads = (self.source.reads - before) if self.source else 0
            remaining = self.mixer.local_pending()
            peak = self.mixer.take_peak()
            await interaction.followup.send(
                embed=make_embed(
                    "確認音",
                    "確認音を鳴らした。\n"
                    f"・Discord が読んだ回数: {reads}（0 なら VC まで届いてない）\n"
                    f"・まだ残ってる: {remaining} バイト（0 なら Discord は受け取ってる）\n"
                    f"・ピーク: {peak}（0 なら無音を作ってる）\n"
                    "ピークがあって無音なら、ミュートか再生側の問題",
                )
            )

        @tree.command(name="fx", description="ラジオ風エフェクトを変える")
        @app_commands.describe(mode="off / band / srs（省略すると今のやつを返す）")
        @app_commands.choices(
            mode=[
                app_commands.Choice(name="srs（バンドパス + 圧縮）", value="srs"),
                app_commands.Choice(name="band（バンドパスだけ）", value="band"),
                app_commands.Choice(name="off（素の声）", value="off"),
            ]
        )
        async def set_fx(interaction: discord.Interaction, mode: app_commands.Choice[str] | None = None):
            if mode is None:
                await interaction.response.send_message(
                    embed=make_embed("エフェクト", FX_LABELS.get(self.mixer.fx, self.mixer.fx)),
                    ephemeral=True,
                )
                return
            try:
                self.mixer.set_fx(mode.value)
            except ValueError as exc:
                await interaction.response.send_message(
                    embed=make_embed("エフェクト", str(exc), "error"), ephemeral=True
                )
                return
            self.state["fx"] = mode.value
            self._save_state()
            await interaction.response.send_message(
                embed=make_embed("エフェクト", FX_LABELS[mode.value], "ok")
            )

        @tree.command(name="tune", description="ch ごとに周波数と変調を決める")
        @app_commands.describe(
            ch="どちらのチャンネルか",
            freq="MHz（例 248.22）。省略するとその ch を空ける",
            mod="am か fm（省略すると今のまま／新規なら am）",
        )
        @app_commands.choices(
            ch=[
                app_commands.Choice(name="ch1", value=1),
                app_commands.Choice(name="ch2", value=2),
            ],
            mod=[
                app_commands.Choice(name="AM", value="am"),
                app_commands.Choice(name="FM", value="fm"),
            ],
        )
        async def tune(
            interaction: discord.Interaction,
            ch: app_commands.Choice[int],
            freq: float | None = None,
            mod: app_commands.Choice[str] | None = None,
        ):
            if self.srs is None:
                await interaction.response.send_message(
                    embed=make_embed("周波数", "先に /connect してね", "error"), ephemeral=True
                )
                return

            await interaction.response.defer()
            index = ch.value - 1
            already = self.slots[index]

            if freq is None:
                self.slots[index] = None
            else:
                if not 0.1 <= freq <= 1300.0:
                    await interaction.followup.send(
                        embed=make_embed("周波数", f"{freq} は MHz の範囲外", "error"), ephemeral=True
                    )
                    return
                if mod is not None:
                    mod_value = mod.value
                elif already is not None:
                    mod_value = already[1]
                else:
                    mod_value = "am"
                if mod_value not in VALID_MODS:
                    await interaction.followup.send(
                        embed=make_embed("周波数", f"mod が変: {mod_value}", "error"), ephemeral=True
                    )
                    return
                self.slots[index] = (freq, mod_value)

            try:
                self._sync_output()
            except Exception as exc:
                traceback.print_exc()
                await interaction.followup.send(
                    embed=make_embed("周波数", f"変えられなかった: {exc}", "error"), ephemeral=True
                )
                return

            lines = [
                f"ch{position} = {radio_label(radio) if radio else '空'}"
                for position, radio in enumerate(self.slots, start=1)
            ]
            await interaction.followup.send(embed=make_embed("周波数", "\n".join(lines), "ok"))

        @tree.command(name="status", description="SRS と VC の状態")
        async def status(interaction: discord.Interaction):
            if self.srs is None:
                await interaction.response.send_message(
                    embed=make_embed("状態", "SRS には繋がってない", "error"), ephemeral=True
                )
                return
            await interaction.response.defer()
            snap = self.srs.snapshot()
            last = "まだ" if snap["last_audio"] is None else f"{int(time.time() - snap['last_audio'])} 秒前"
            buffered = sum(self.mixer.pending(freq) for freq in self.mixer.keys()) // 96
            state = "居ない"
            if self.voice and self.voice.is_connected():
                member = getattr(self.voice.guild, "me", None)
                member_voice = getattr(member, "voice", None)
                flags = [
                    f"再生中={self.voice.is_playing()}",
                    f"loop={time.monotonic() - self._loop_tick:.1f}s前",
                    f"self_mute={self.voice.self_mute}",
                    f"read={self.source.reads if self.source else 0}",
                    f"読み出しエラー={self.source.errors if self.source else 0}",
                    f"opus={'ok' if discord.opus.is_loaded() else 'なし'}",
                    f"latency={_latency_text(self.voice)}",
                ]
                if member_voice is not None:
                    flags.append(f"サーバーミュート={'ON' if member_voice.mute else 'off'}")
                    flags.append(f"サーバーdeafen={'ON' if member_voice.deaf else 'off'}")
                state = f"{self.voice.channel.name} / " + " ".join(flags)
            lines = [
                f"**{snap['host']}:{snap['port']}** ({snap['name']})",
                f"接続: {'OK' if snap['connected'] else '切れてる'} / VoIP: {'OK' if snap['ready'] else '待ち'}",
                f"周波数: {radios_label(self._radios())}",
                f"エフェクト: {FX_LABELS.get(self.mixer.fx, self.mixer.fx)}",
                f"受信: {snap['packets']} パケット / 再生: {self.audio_frames} / 最後の音: {last}",
                f"バッファ: {buffered} ms / 取りこぼし {self.mixer.underruns}",
                f"VC: {state}",
            ]
            if snap["error"]:
                lines.append(f"エラー: {snap['error']}")
            await interaction.followup.send(
                embed=make_embed("状態", "\n".join(lines), "ok" if snap["connected"] else "error")
            )

        @tree.command(name="who", description="どの周波数に誰がいるか（SRS のクライアント一覧から）")
        async def who(interaction: discord.Interaction):
            if self.srs is None:
                await interaction.response.send_message(
                    embed=make_embed("周波数にいる人", "SRS に繋がってないの", "error"), ephemeral=True
                )
                return
            lines = who_lines(self.srs.clients(), exclude_guid=self.srs.guid)
            if not lines:
                await interaction.response.send_message(
                    embed=make_embed("周波数にいる人", "誰も周波数に乗ってないみたい"), ephemeral=True
                )
                return
            await interaction.response.send_message(
                embed=make_embed("周波数にいる人", "\n".join(lines)[:1900])
            )


def main() -> None:
    if not TOKEN:
        print("DISCORD_TOKEN がない（.env を見て）", file=sys.stderr)
        raise SystemExit(2)
    print(f"srs-bridge build={BUILD}")
    print(f"dave: {dave_status()}")
    patch_dave_transitions()
    # discord.py の警告（davey が無い等）を黙らせない
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if os.environ.get("SRS_DEBUG", "").strip() in {"1", "true", "yes"}:
        # DAVE(MLS) のやり取りが見たいとき用
        for name in ("discord.gateway", "discord.voice_state", "discord.voice_client"):
            logging.getLogger(name).setLevel(logging.DEBUG)
        print("discord の DEBUG ログ有効", file=sys.stderr, flush=True)
    if os.environ.get("SRS_STACKDUMP", "").strip() in {"1", "true", "yes"}:
        faulthandler.enable()
        faulthandler.dump_traceback_later(15, repeat=True)
        print("スタックダンプ有効（15 秒ごとに全スレッドの山を出す）", file=sys.stderr, flush=True)
    loaded = ensure_opus()
    if loaded is None:
        print(
            "libopus を読み込めない（libopus0 を入れるか OPUS_LIB で .so を指す）。PCM の音は出ない",
            file=sys.stderr,
        )
    else:
        print(f"opus: {loaded}")
    SrsBridge().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
