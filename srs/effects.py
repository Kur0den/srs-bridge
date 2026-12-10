"""SRS の受信側に近いラジオ風エフェクト。

SRS の `DefaultRadioModels.BuildArc210()` の RxEffect は
1 次ハイパス 270 Hz と 1 次ローパス 4500 Hz、`NoiseGain = -33`（dB）のノイズ床。
ここはそれを 48 kHz / モノラル / int16 の前段（float）で真似るだけの小さな実装。

外部依存は足さない（numpy も scipy も使わない）。48k サンプル/秒で
1 次 IIR 2 段なら Python でも十分間に合う。
"""

from __future__ import annotations

import math

RATE = 48000
MODES = ("off", "band", "srs")
DEFAULT_MODE = "srs"

HPF_HZ = 270.0
LPF_HZ = 4500.0
INT16_MAX = 32767

# 圧縮（コンプレッサ）。SRS のサイドチェインは 1.18:1 ととても優しいので、
# 「ラジオっぽく詰まる」あたりまで効かせる。音量が下がりすぎないよう makeup で戻す。
COMP_THRESHOLD_DB = -20.0
COMP_RATIO = 3.0
COMP_ATTACK_MS = 5.0
COMP_RELEASE_MS = 150.0
COMP_MAKEUP_DB = 6.0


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


class Compressor:
    """素直なフィードフォワードのコンプレッサ。

    しきい値を超えたぶんを ratio で潰し、makeup で持ち上げる。
    アタックは 10 ms、リリースは 200 ms くらい（声が「詰まって」聞こえるあたり）。
    """

    def __init__(
        self,
        threshold_db: float = COMP_THRESHOLD_DB,
        ratio: float = COMP_RATIO,
        attack_ms: float = COMP_ATTACK_MS,
        release_ms: float = COMP_RELEASE_MS,
        makeup_db: float = COMP_MAKEUP_DB,
        rate: int = RATE,
    ) -> None:
        self.threshold = 10.0 ** (threshold_db / 20.0)
        self.ratio = max(1.0, ratio)
        self.attack = 1.0 - math.exp(-1.0 / max(1.0, rate * attack_ms / 1000.0))
        self.release = 1.0 - math.exp(-1.0 / max(1.0, rate * release_ms / 1000.0))
        self.makeup = 10.0 ** (makeup_db / 20.0)
        self.envelope = 0.0

    def process(self, x: float) -> float:
        level = abs(x)
        coeff = self.attack if level > self.envelope else self.release
        self.envelope += coeff * (level - self.envelope)

        gain = 1.0
        if self.envelope > self.threshold:
            # 振幅で (th/env)^(1 - 1/ratio) だけ落とす
            gain = (self.threshold / self.envelope) ** (1.0 - 1.0 / self.ratio)
        return x * gain * self.makeup


def _clip(value: float) -> int:
    scaled = int(round(value * INT16_MAX))
    if scaled > INT16_MAX:
        return INT16_MAX
    if scaled < -INT16_MAX:
        return -INT16_MAX
    return scaled


class RadioEffect:
    """モード付きのエフェクト。フィルタの状態はフレームをまたいで保持する。"""

    def __init__(self, mode: str = DEFAULT_MODE, rate: int = RATE) -> None:
        self.rate = rate
        self._hpf = OnePoleHighPass(HPF_HZ, rate)
        self._lpf = OnePoleLowPass(LPF_HZ, rate)
        self._comp = Compressor(rate=rate)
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
        comp = self._comp
        compress = self.mode == "srs"

        out: list[int] = []
        append = out.append
        for sample in samples:
            value = lpf.process(hpf.process(sample / 32768.0))
            if compress:
                value = comp.process(value)
            append(_clip(value))
        return out
