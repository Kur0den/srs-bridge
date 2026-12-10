#!/usr/bin/env python3
"""Discord 抜きで SRS に繋いで、本当に音が来るかを確かめる。

  PYTHONPATH= uv run python tools/probe.py --preset fox3 --seconds 30

受信したフレーム数を周波数ごとに出し、最初の音を out.wav（48 kHz モノラル）に残す。
"""

from __future__ import annotations

import argparse
import sys
import time
import wave
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from srs.audio import OpusError, OpusStream  # noqa: E402
from srs.client import SrsClient  # noqa: E402
from srs.presets import PresetError, load_presets  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", required=True, help="presets.yaml の name")
    parser.add_argument("--presets", default="presets.yaml", help="presets.yaml のパス")
    parser.add_argument("--seconds", type=float, default=30.0, help="何秒聞くか")
    parser.add_argument("--out", default="out.wav", help="書き出す wav")
    parser.add_argument("--name", default="える-probe", help="SRS のクライアント名")
    args = parser.parse_args()

    try:
        presets = load_presets(args.presets)
    except PresetError as exc:
        print(f"presets.yaml が読めない: {exc}", file=sys.stderr)
        return 2
    preset = presets.get(args.preset)
    if preset is None:
        print(f"{args.preset} が無い。あるのは: {', '.join(presets) or '(空)'}", file=sys.stderr)
        return 2

    try:
        decoder = OpusStream()
    except OpusError as exc:
        print(f"libopus が無い: {exc}", file=sys.stderr)
        return 2

    counts: Counter[float] = Counter()
    pcm_chunks: list[bytes] = []
    decoded_bytes = 0
    max_bytes = 48000 * 2 * 10  # 最初の 10 秒だけ残す

    def on_frame(frame) -> None:
        nonlocal decoded_bytes
        counts[round(frame.frequency_mhz, 3)] += 1
        if decoded_bytes >= max_bytes:
            return
        try:
            pcm = decoder.decode(frame.audio)
        except OpusError:
            return
        if pcm:
            pcm_chunks.append(pcm)
            decoded_bytes += len(pcm)

    client = SrsClient(
        host=preset.host,
        port=preset.port,
        name=args.name,
        coalition=preset.coalition,
        freqs=preset.freqs,
        mod=preset.mod,
        password=preset.password,
        on_frame=on_frame,
        on_log=lambda message: print(f"[srs] {message}", flush=True),
    )

    print(f"{preset.name} に {args.seconds:.0f} 秒だけ繋ぐ（{preset.freq_label}）")
    client.start()
    started = time.monotonic()
    try:
        while True:
            remaining = args.seconds - (time.monotonic() - started)
            if remaining <= 0:
                break
            time.sleep(min(5.0, remaining))
            snap = client.snapshot()
            print(
                f"  {time.monotonic() - started:5.1f}s 接続={snap['connected']} VoIP={snap['ready']} "
                f"パケット={snap['packets']} 周波数={dict(counts)}",
                flush=True,
            )
    finally:
        client.stop()

    snap = client.snapshot()
    print(f"\n合計 {snap['packets']} パケット / {dict(counts)}")
    if snap["error"]:
        print(f"エラー: {snap['error']}")

    if pcm_chunks:
        out = Path(args.out)
        with wave.open(str(out), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes(b"".join(pcm_chunks))
        print(f"音を {out} に書いた（{decoded_bytes // 2 / 48000:.1f} 秒ぶん）")
    elif snap["connected"] and snap["ready"]:
        print("音声フレームは来なかった。周波数に誰も送っていないか、暗号化されているかも。")
    return 0 if snap["packets"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
