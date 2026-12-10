"""SRS の受信側に近いラジオ風エフェクト。

SRS の `DefaultRadioModels.BuildArc210()` の RxEffect は
1 次ハイパス 270 Hz と 1 次ローパス 4500 Hz、`NoiseGain = -33`（dB）のノイズ床。
ここはそれを 48 kHz / モノラル / int16 の前段（float）で真似るだけの小さな実装。

外部依存は足さない（numpy も scipy も使わない）。48k サンプル/秒で
1 次 IIR 2 段なら Python でも十分間に合う。
"""

from __future__ import annotations

import math
import random

RATE = 48000
MODES = ("off", "band", "srs")
DEFAULT_MODE = "srs"

HPF_HZ = 270.0
LPF_HZ = 4500.0
NOISE_DB = -33.0
INT16_MAX = 32767
# これ以上の音が来たら「送信中」とみなしてノイズを乗せる（int16 の振幅）
NOISE_GATE_PEAK = 300
# 送信が切れてからノイズを止めるまでの尾（ms）
NOISE_TAIL_MS = 300


class OnePoleHighPass:
    """1 次ハイパス。y[n] = a * (y[n-1] + x[n] - x[n-1])"""

    def __init__(self, freq: float, rate: int = RATE) -> None:
        self.a = math.exp(-2.0 * math.pi * float(freq) / rate)
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process(self, x: float) -> float:
        y = self.a * (self._prev_y + x - self._prev_x)
        self._prev_x = x
        self._prev_y = y
        return y


class OnePoleLowPass:
    """1 次ローパス。y[n] = y[n-1] + a * (x[n] - y[n-1])"""

    def __init__(self, freq: float, rate: int = RATE) -> None:
        self.a = 1.0 - math.exp(-2.0 * math.pi * float(freq) / rate)
        self._prev_y = 0.0

    def process(self, x: float) -> float:
        y = self._prev_y + self.a * (x - self._prev_y)
        self._prev_y = y
        return y


class NoiseTable:
    """ガウス雑音を表で持って循環させる（毎サンプル乱数を引かない）。"""

    def __init__(
        self,
        level_db: float = NOISE_DB,
        size: int = 4096,
        seed: int = 20261210,
        scale: float = 1.0,
    ) -> None:
        amplitude = 10.0 ** (level_db / 20.0) * float(scale)
        rng = random.Random(seed)
        self._table = [rng.gauss(0.0, 1.0) * amplitude for _ in range(size)]
        self._index = 0

    def next(self) -> float:
        value = self._table[self._index]
        self._index = (self._index + 1) % len(self._table)
        return value


def _clip(value: float) -> int:
    scaled = int(round(value * INT16_MAX))
    if scaled > INT16_MAX:
        return INT16_MAX
    if scaled < -INT16_MAX:
        return -INT16_MAX
    return scaled


class RadioEffect:
    """モード付きのエフェクト。フィルタの状態はフレームをまたいで保持する。"""

    def __init__(self, mode: str = DEFAULT_MODE, rate: int = RATE, noise_scale: float = 1.0) -> None:
        self.rate = rate
        self._hpf = OnePoleHighPass(HPF_HZ, rate)
        self._lpf = OnePoleLowPass(LPF_HZ, rate)
        # ノイズはゲインの後ろで -33 dBFS になるように、ゲイン分だけ下げて足す
        self._noise = NoiseTable(scale=noise_scale)
        self._tail_frames = max(1, int(NOISE_TAIL_MS / 20))
        self._tail = 0
        self.mode = DEFAULT_MODE
        self.set_mode(mode)

    def set_mode(self, mode: str) -> str:
        if mode not in MODES:
            raise ValueError(f"mode は {'/'.join(MODES)} のどれか: {mode}")
        self.mode = mode
        return self.mode

    def process(self, samples: list[int]) -> list[int]:
        if self.mode == "off":
            return samples

        hpf = self._hpf
        lpf = self._lpf
        with_noise = False
        if self.mode == "srs":
            # 送信中のときだけノイズを乗せる（無音のときは静かに）。
            peak = max((abs(sample) for sample in samples), default=0)
            if peak >= NOISE_GATE_PEAK:
                self._tail = self._tail_frames
            with_noise = self._tail > 0
            if self._tail > 0:
                self._tail -= 1

        noise = self._noise
        out: list[int] = []
        append = out.append
        for sample in samples:
            value = lpf.process(hpf.process(sample / 32768.0))
            if with_noise:
                value += noise.next()
            append(_clip(value))
        return out
