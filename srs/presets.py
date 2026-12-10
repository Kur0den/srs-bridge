"""presets.yaml の読み込み。

接続先はリポジトリに書かず、デプロイ先に置いた presets.yaml から毎回読み直す
（compose で `/app/presets.yaml` に read-only で mount する想定）。
壊れたファイルは例外にして、コマンドの返信にそのまま出す。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .protocol import COALITIONS, MODULATIONS


class PresetError(Exception):
    """presets.yaml が読めない・内容が変。"""


@dataclass(frozen=True)
class Preset:
    name: str
    host: str
    port: int
    coalition: str
    freqs: tuple[float, ...]
    mod: str = "am"
    password: str | None = field(default=None, repr=False)

    @property
    def freq_label(self) -> str:
        return " / ".join(f"{freq:.3f} {self.mod.upper()}" for freq in self.freqs)


_ALLOWED_KEYS = {"name", "host", "port", "coalition", "freqs", "mod", "password_env"}


def _parse_freq(raw: object, where: str) -> float:
    try:
        value = float(raw)  # str でも数値でも受ける
    except (TypeError, ValueError) as exc:
        raise PresetError(f"{where}: 周波数が数値じゃない ({raw!r})") from exc
    if not 0.1 <= value <= 1300.0:
        raise PresetError(f"{where}: 周波数が MHz の範囲外 ({value})")
    return value


def _parse_entry(entry: object, index: int) -> Preset:
    where = f"presets[{index}]"
    if not isinstance(entry, dict):
        raise PresetError(f"{where}: マッピングじゃない")

    unknown = set(entry) - _ALLOWED_KEYS
    if unknown:
        raise PresetError(f"{where}: 知らないキー {', '.join(sorted(unknown))}")

    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PresetError(f"{where}: name が無い")

    host = entry.get("host")
    if not isinstance(host, str) or not host.strip():
        raise PresetError(f"{name}: host が無い")

    port = entry.get("port", 5002)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise PresetError(f"{name}: port が変 ({port!r})")

    coalition = entry.get("coalition", "blue")
    if coalition not in COALITIONS:
        raise PresetError(f"{name}: coalition は {'/'.join(COALITIONS)} のどれか")

    mod = entry.get("mod", "am")
    if mod not in MODULATIONS or mod in {"disabled", "intercom"}:
        raise PresetError(f"{name}: mod は am か fm")

    raw_freqs = entry.get("freqs")
    if not isinstance(raw_freqs, list) or not raw_freqs:
        raise PresetError(f"{name}: freqs が空")
    if len(raw_freqs) > 2:
        raise PresetError(f"{name}: freqs は 2 つまで")
    freqs = tuple(_parse_freq(value, f"{name}.freqs[{i}]") for i, value in enumerate(raw_freqs))

    password = None
    password_env = entry.get("password_env")
    if password_env is not None:
        if not isinstance(password_env, str) or not password_env.strip():
            raise PresetError(f"{name}: password_env は変数名")
        password = os.environ.get(password_env)
        if not password:
            raise PresetError(f"{name}: 環境変数 {password_env} が空（.env を見て）")

    return Preset(
        name=name.strip(),
        host=host.strip(),
        port=port,
        coalition=coalition,
        freqs=freqs,
        mod=mod,
        password=password,
    )


def load_presets(path: str | Path) -> dict[str, Preset]:
    """毎回ファイルを読み直す。名前で引ける dict を返す。"""
    file = Path(path)
    if not file.is_file():
        raise PresetError(f"{file} が無い")

    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PresetError(f"{file.name} が読めない: {exc}") from exc
    except OSError as exc:
        raise PresetError(f"{file} が読めない: {exc}") from exc

    if raw is None:
        return {}

    if isinstance(raw, dict):
        unknown = set(raw) - {"presets"}
        if unknown:
            raise PresetError(f"知らないキー: {', '.join(sorted(unknown))}")
        entries = raw.get("presets") or []
    elif isinstance(raw, list):
        entries = raw
    else:
        raise PresetError("presets: にリストを書く")

    if not isinstance(entries, list):
        raise PresetError("presets: がリストじゃない")

    presets: dict[str, Preset] = {}
    for index, entry in enumerate(entries):
        preset = _parse_entry(entry, index)
        if preset.name in presets:
            raise PresetError(f"名前が重複してる: {preset.name}")
        presets[preset.name] = preset
    return presets
