"""SRS の音声を Discord の VC に流すボット。

Discord 側は「指示を受けて VC に入る・抜ける」だけ。SRS 側の受信は `srs.client` が
別スレッドで回し、デコードした PCM を `srs.audio.Mixer` に積む。
AudioSource.read() は Discord の音声スレッドから呼ばれるので、Mixer の中でロックする。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import traceback
from pathlib import Path

import discord
from discord import app_commands

from srs.audio import FRAME_MS, Mixer, OpusError, OpusStream
from srs.client import SrsClient
from srs.presets import PresetError, load_presets
from srs.protocol import MODULATIONS

ROOT = Path(__file__).resolve().parent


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
NAME = os.environ.get("SRS_NAME", "").strip() or "える-bridge"
DEFAULT_PRESET = os.environ.get("SRS_DEFAULT_PRESET", "").strip()
GAIN_DB = _float("SRS_GAIN_DB", 6.0)
CEILING = _float("SRS_CEILING", 0.708)


def load_state() -> dict:
    if not STATE_PATH.is_file():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class RadioAudioSource(discord.AudioSource):
    """Mixer から 20 ms ずつ引くだけ。終わらない（VC に居る間は回し続ける）。"""

    def __init__(self, mixer: Mixer) -> None:
        self.mixer = mixer

    def read(self) -> bytes:
        try:
            return self.mixer.read()
        except Exception:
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

        self.mixer = Mixer(gain_db=GAIN_DB, ceiling=CEILING)
        self.decoder: OpusStream | None = None
        self.srs: SrsClient | None = None
        self.voice: discord.VoiceClient | None = None
        self.state = load_state()
        self._register_commands()

    # ---- 起動 ----------------------------------------------------------

    async def setup_hook(self) -> None:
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
            self._connect_preset(preset, self.state.get("freqs") or None)

    # ---- SRS -----------------------------------------------------------

    def _ensure_decoder(self) -> bool:
        if self.decoder is not None:
            return True
        try:
            self.decoder = OpusStream()
            return True
        except OpusError as exc:
            print(f"libopus が無い: {exc}", file=sys.stderr)
            return False

    def _on_frame(self, frame) -> None:
        decoder = self.decoder
        if decoder is None or not frame.audio:
            return
        try:
            pcm = decoder.decode(frame.audio)
        except OpusError:
            return
        freqs, _ = self.srs.radios() if self.srs else ((), "am")
        for slot, configured in enumerate(freqs):
            if any(abs(frame_freq / 1e6 - configured) < 0.001 for frame_freq in frame.frequencies):
                self.mixer.push(slot, pcm)

    def _connect_preset(self, preset_name: str, freqs_override: list[float] | None = None) -> str:
        if not self._ensure_decoder():
            raise RuntimeError("libopus（libopus0）が見つからない")
        presets = load_presets(PRESETS_PATH)
        preset = presets.get(preset_name)
        if preset is None:
            raise KeyError(preset_name)

        if self.srs is not None:
            self.srs.stop()
            self.srs = None

        freqs = tuple(freqs_override) if freqs_override else preset.freqs
        self.mixer.clear()
        for slot in list(range(2)):
            self.mixer.drop_radio(slot)
        for slot in range(len(freqs)):
            self.mixer.add_radio(slot)

        client = SrsClient(
            host=preset.host,
            port=preset.port,
            name=NAME,
            coalition=preset.coalition,
            freqs=freqs,
            mod=preset.mod,
            password=preset.password,
            on_frame=self._on_frame,
            on_log=lambda message: print(f"[srs] {message}"),
        )
        client.start()
        self.srs = client

        self.state.update({"preset": preset.name, "freqs": list(freqs), "mod": preset.mod})
        self._save_state()
        return f"{preset.name}（{preset.host}:{preset.port}）に繋いだ。{preset.mod.upper()} " + " / ".join(
            f"{freq:.3f}" for freq in freqs
        )

    def _save_state(self) -> None:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = dict(self.state)
        if self.voice is not None and self.voice.channel is not None:
            data["voice_channel"] = self.voice.channel.id
        STATE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ---- コマンド ------------------------------------------------------

    def _register_commands(self) -> None:
        tree = self.tree

        @tree.command(name="presets", description="接続先のプリセットを出す")
        async def presets(interaction: discord.Interaction):
            try:
                loaded = load_presets(PRESETS_PATH)
            except PresetError as exc:
                await interaction.response.send_message(f"presets.yaml が読めない: {exc}", ephemeral=True)
                return
            if not loaded:
                await interaction.response.send_message("プリセットが空なの", ephemeral=True)
                return
            current = self.state.get("preset")
            lines = []
            for preset in loaded.values():
                mark = "▶" if preset.name == current else "・"
                lines.append(
                    f"{mark} **{preset.name}** — {preset.host}:{preset.port} / {preset.freq_label} / {preset.coalition}"
                )
            await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

        @tree.command(name="connect", description="プリセットに繋ぐ")
        @app_commands.describe(preset="presets.yaml の名前")
        async def connect(interaction: discord.Interaction, preset: str):
            await interaction.response.defer()
            try:
                message = self._connect_preset(preset)
            except KeyError:
                await interaction.followup.send(f"その名前のプリセットは無いの: {preset}")
                return
            except PresetError as exc:
                await interaction.followup.send(f"presets.yaml が読めない: {exc}")
                return
            except Exception as exc:
                traceback.print_exc()
                await interaction.followup.send(f"繋げなかった: {type(exc).__name__}: {exc}")
                return
            await interaction.followup.send(message)

        @tree.command(name="disconnect", description="SRS から切る（VC には残る）")
        async def disconnect(interaction: discord.Interaction):
            if self.srs is None:
                await interaction.response.send_message("繋がってないの", ephemeral=True)
                return
            self.srs.stop()
            self.srs = None
            self.mixer.clear()
            self.state.pop("preset", None)
            self._save_state()
            await interaction.response.send_message("SRS から切った")

        @tree.command(name="join", description="VC に入って SRS の音を流す")
        @app_commands.describe(channel="入る VC（省略すると実行者と同じ）")
        async def join(interaction: discord.Interaction, channel: discord.VoiceChannel | None = None):
            target = channel
            if target is None and interaction.user.voice:
                target = interaction.user.voice.channel
            if target is None:
                await interaction.response.send_message("先に VC に入ってね", ephemeral=True)
                return
            try:
                if self.voice and self.voice.is_connected():
                    if self.voice.channel and self.voice.channel.id != target.id:
                        await self.voice.move_to(target)
                else:
                    self.voice = await target.connect(self_deaf=True)
            except Exception as exc:
                traceback.print_exc()
                await interaction.response.send_message(f"VC に入れなかった: {exc}", ephemeral=True)
                return

            if self.voice.is_playing():
                self.voice.stop()
            self.voice.play(RadioAudioSource(self.mixer))
            self._save_state()

            state = self.srs.snapshot() if self.srs else None
            if state and state["connected"]:
                detail = f"SRS: {state['freqs'] and ', '.join(f'{f:.3f}' for f in state['freqs'])} {state['mod'].upper()}"
            else:
                detail = "SRS はまだ繋がってない（/connect してね）"
            await interaction.response.send_message(f"{target.name} に入った。{detail}")

        @tree.command(name="leave", description="VC から抜ける")
        async def leave(interaction: discord.Interaction):
            if self.voice and self.voice.is_connected():
                await self.voice.disconnect()
                self.voice = None
                self.mixer.clear()
                self._save_state()
                await interaction.response.send_message("抜けた")
            else:
                await interaction.response.send_message("まだ居ないの", ephemeral=True)

        @tree.command(name="tune", description="聞く周波数を変える（最大 2 つ）")
        @app_commands.describe(
            freq1="MHz（例 248.22）",
            freq2="2 つめの MHz（省略可）",
            mod="am か fm（省略すると今のまま）",
        )
        @app_commands.choices(mod=[app_commands.Choice(name="AM", value="am"), app_commands.Choice(name="FM", value="fm")])
        async def tune(
            interaction: discord.Interaction,
            freq1: float,
            freq2: float | None = None,
            mod: app_commands.Choice[str] | None = None,
        ):
            if self.srs is None:
                await interaction.response.send_message("先に /connect してね", ephemeral=True)
                return
            freqs = [freq1] + ([freq2] if freq2 is not None else [])
            for freq in freqs:
                if not 0.1 <= freq <= 1300.0:
                    await interaction.response.send_message(f"{freq} は MHz の範囲外", ephemeral=True)
                    return
            mod_value = (mod.value if mod else self.srs.radios()[1])
            freqs_now, _ = self.srs.radios()
            try:
                self.srs.set_radios(tuple(freqs), mod_value)
            except Exception as exc:
                await interaction.response.send_message(f"変えられなかった: {exc}", ephemeral=True)
                return

            self.mixer.clear()
            for slot in range(max(len(freqs_now), len(freqs))):
                self.mixer.drop_radio(slot)
            for slot in range(len(freqs)):
                self.mixer.add_radio(slot)

            self.state.update({"freqs": freqs, "mod": mod_value})
            self._save_state()
            await interaction.response.send_message(
                f"{mod_value.upper()} " + " / ".join(f"{freq:.3f}" for freq in freqs) + " を聴いてる"
            )

        @tree.command(name="status", description="SRS と VC の状態")
        async def status(interaction: discord.Interaction):
            if self.srs is None:
                await interaction.response.send_message("SRS には繋がってない", ephemeral=True)
                return
            snap = self.srs.snapshot()
            last = "まだ" if snap["last_audio"] is None else f"{int(time.time() - snap['last_audio'])} 秒前"
            freqs = " / ".join(f"{freq:.3f}" for freq in snap["freqs"]) or "なし"
            lines = [
                f"**{snap['host']}:{snap['port']}** ({snap['name']})",
                f"接続: {'OK' if snap['connected'] else '切れてる'} / VoIP: {'OK' if snap['ready'] else '待ち'}",
                f"周波数: {freqs} {snap['mod'].upper()}",
                f"受信: {snap['packets']} パケット / 最後の音: {last}",
                f"VC: {self.voice.channel.name if self.voice and self.voice.channel else '居ない'}",
            ]
            if snap["error"]:
                lines.append(f"エラー: {snap['error']}")
            await interaction.response.send_message("\n".join(lines))


def main() -> None:
    if not TOKEN:
        print("DISCORD_TOKEN がない（.env を見て）", file=sys.stderr)
        raise SystemExit(2)
    if not MODULATIONS:
        raise SystemExit(2)
    SrsBridge().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
