"""SRS の Opus 音声を Discord 用の 48 kHz ステレオ PCM にする。

SRS の音声は 16 kHz モノラル・40 ms フレームの Opus。デコーダを 48 kHz で開けば
そのまま 48 kHz で出てくるので、リサンプルは要らない。Discord は 48 kHz
ステレオ s16le の 20 ms（3840 バイト）を AudioSource.read() から期待している。
"""

from __future__ import annotations

import math
import threading
from array import array

from .effects import RadioEffect

RATE = 48000
CHANNELS_OUT = 2
FRAME_MS = 20
FRAME_SAMPLES = RATE // 1000 * FRAME_MS  # 960
FRAME_BYTES = FRAME_SAMPLES * 2 * CHANNELS_OUT  # 3840

# Opus の 1 パケットに入る最大サンプル数（120 ms @ 48 kHz）
_MAX_OPUS_SAMPLES = RATE // 1000 * 120


class OpusError(RuntimeError):
    """libopus が無い・デコードできない。"""


def _load_opuslib():
    """opuslib を読む。OPUS_LIB があればその .so を使う。

    opuslib は import 時に `ctypes.util.find_library('opus')` を呼ぶので、
    ldconfig に載っていない場所（開発機で .deb を展開しただけ等）でも
    環境変数 1 つで指せるようにしておく。Docker では libopus0 を入れるので不要。
    """
    import ctypes.util
    import os

    lib_path = os.environ.get("OPUS_LIB", "").strip()
    if not lib_path:
        import opuslib

        return opuslib

    original = ctypes.util.find_library
    ctypes.util.find_library = lambda name: lib_path if name == "opus" else original(name)
    try:
        import opuslib
    finally:
        ctypes.util.find_library = original
    return opuslib


class OpusStream:
    """Opus パケット → 48 kHz モノラル s16le。"""

    def __init__(self, rate: int = RATE) -> None:
        try:
            opuslib = _load_opuslib()

            self._decoder = opuslib.Decoder(rate, 1)
        except Exception as exc:  # pragma: no cover - 環境依存
            raise OpusError(f"libopus を開けない: {exc}") from exc
        self.rate = rate

    def decode(self, packet: bytes) -> bytes:
        if not packet:
            return b""
        try:
            return self._decoder.decode(bytes(packet), _MAX_OPUS_SAMPLES)
        except Exception as exc:  # pragma: no cover - 壊れたパケット
            raise OpusError(f"デコードできない: {exc}") from exc

    def close(self) -> None:
        decoder = getattr(self, "_decoder", None)
        if decoder is not None:
            try:
                decoder.destroy()
            except Exception:  # pragma: no cover
                pass
            self._decoder = None


class GainLimiter:
    """固定ゲイン + ソフトニーのリミッタ。状態を持たない 1 フレーム単位の処理。"""

    def __init__(self, gain_db: float = 6.0, ceiling: float = 0.708) -> None:
        self.gain = 10 ** (float(gain_db) / 20.0)
        self.ceiling = max(0.05, min(0.999, float(ceiling)))
        self.knee = self.ceiling * 0.7

    def scale(self, sample: int) -> float:
        value = abs(sample) / 32768.0 * self.gain
        if value <= self.knee:
            return value
        span = self.ceiling - self.knee
        return self.knee + span * math.tanh((value - self.knee) / span)

    def process(self, samples: array) -> array:
        out = array("h", bytes(len(samples) * 2))
        for index, sample in enumerate(samples):
            value = min(self.ceiling, self.scale(sample))
            scaled = int(round(value * 32767))
            out[index] = -scaled if sample < 0 else scaled
        return out


class Mixer:
    """周波数ごとのバッファを混ぜて 20 ms のステレオフレームを吐く。

    AudioSource.read() は別スレッドから呼ばれるので、読み出しは必ずロックの中で完結させる。
    音が足りないときは無音で埋めて、残りは次に回す（欠けを切り捨てない）。
    """

    def __init__(
        self,
        gain_db: float = 6.0,
        ceiling: float = 0.708,
        jitter_ms: int = 50,
        max_buffer_ms: int = 400,
        fx: str = "off",
    ) -> None:
        self.limiter = GainLimiter(gain_db, ceiling)
        # ノイズ床がゲインで持ち上がらないように、逆の倍率を渡す
        self.effect = RadioEffect(fx, noise_scale=10.0 ** (-float(gain_db) / 20.0))
        self._need_bytes = FRAME_SAMPLES * 2
        self._jitter_seconds = jitter_ms / 1000.0
        self._max_bytes = RATE // 1000 * max_buffer_ms * 2
        self._buffers: dict[float, bytearray] = {}
        self._local = bytearray()  # /test の確認音など、SRS 以外から差し込む音
        self._lock = threading.Lock()
        self.underruns = 0
        self.last_peak = 0  # 直近フレームの振幅（0 なら無音を送ってる）
        self.peak = 0  # 前回の問い合わせ以降の最大振幅

    # ---- バッファ管理 ------------------------------------------------------

    @property
    def fx(self) -> str:
        return self.effect.mode

    def set_fx(self, mode: str) -> str:
        return self.effect.set_mode(mode)

    def sync_keys(self, keys: list[float]) -> None:
        """聞く周波数の集合を合わせる（key は MHz）。消えた枠は落とす。"""
        with self._lock:
            wanted = set(keys)
            for key in list(self._buffers):
                if key not in wanted:
                    del self._buffers[key]
            for key in keys:
                self._buffers.setdefault(key, bytearray())

    def keys(self) -> list[float]:
        with self._lock:
            return list(self._buffers)

    def add_radio(self, key: float) -> None:
        with self._lock:
            self._buffers.setdefault(key, bytearray())

    def drop_radio(self, key: float) -> None:
        with self._lock:
            self._buffers.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            for buffer in self._buffers.values():
                buffer.clear()
            self._local.clear()

    def push_local(self, pcm: bytes) -> None:
        """SRS とは別枠で積む（/test の確認音）。"""
        if not pcm:
            return
        with self._lock:
            self._local.extend(pcm)
            overflow = len(self._local) - self._max_bytes
            if overflow > 0:
                del self._local[:overflow]

    def take_peak(self) -> int:
        """前回の呼び出し以降の最大振幅を取り出してリセットする。"""
        with self._lock:
            peak = self.peak
            self.peak = 0
            return peak

    def local_pending(self) -> int:
        with self._lock:
            return len(self._local)

    def push(self, key: int, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            buffer = self._buffers.get(key)
            if buffer is None:
                return
            buffer.extend(pcm)
            overflow = len(buffer) - self._max_bytes
            if overflow > 0:
                del buffer[:overflow]

    def pending(self, key: int) -> int:
        with self._lock:
            return len(self._buffers.get(key, b""))

    def jitter_samples(self) -> int:
        return int(self._jitter_seconds * RATE)

    # ---- 読み出し ----------------------------------------------------------

    def read(self) -> bytes:
        with self._lock:
            chunks: list[bytes] = []
            for key, buffer in self._buffers.items():
                if len(buffer) >= self._need_bytes:
                    chunks.append(bytes(buffer[: self._need_bytes]))
                    del buffer[: self._need_bytes]
                else:
                    chunks.append(bytes(self._need_bytes))
                    if buffer:
                        self.underruns += 1
            if self._local:
                if len(self._local) >= self._need_bytes:
                    chunks.append(bytes(self._local[: self._need_bytes]))
                    del self._local[: self._need_bytes]
                else:
                    chunks.append(bytes(self._need_bytes))
        # ロックは取り出しまで。ミックスは外でやる（重い処理で他のスレッドを止めない）。

        if not chunks and self.effect.mode != "srs":
            # ノイズ床が無いモードでは無音をそのまま返す（速い道）
            return bytes(FRAME_BYTES)

        # array('h') に足すと 16bit を超えた瞬間 OverflowError で落ちる（しかも無音で隠れる）。
        # Python の int で足してからエフェクトとリミッタに渡す。
        mixed: list[int] = [0] * FRAME_SAMPLES
        for chunk in chunks:
            samples = array("h")
            samples.frombytes(chunk)
            for index, sample in enumerate(samples):
                mixed[index] += sample

        processed = self.effect.process(mixed)
        limited = self.limiter.process(processed)
        self.last_peak = max((abs(value) for value in limited), default=0)
        if self.last_peak > self.peak:
            self.peak = self.last_peak

        stereo = array("h", bytes(FRAME_BYTES))
        stereo[0::2] = limited
        stereo[1::2] = limited
        return stereo.tobytes()
