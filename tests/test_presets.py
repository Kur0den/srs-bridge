"""presets.yaml の読み込み。"""

from __future__ import annotations

import pytest

from srs.presets import PresetError, load_presets

VALID = """
presets:
  - name: fox3
    host: 192.168.0.10
    port: 5002
    coalition: blue
    freqs: [248.22, 120.3]
    mod: am
  - name: local
    host: 127.0.0.1
    freqs: [30.0]
    mod: fm
"""


def write(tmp_path, text: str):
    path = tmp_path / "presets.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_valid_file(tmp_path):
    presets = load_presets(write(tmp_path, VALID))

    assert set(presets) == {"fox3", "local"}
    fox3 = presets["fox3"]
    assert fox3.port == 5002
    assert fox3.freqs == (248.22, 120.3)
    assert fox3.radios == ((248.22, "am"), (120.3, "am"))
    assert fox3.coalition == "blue"
    assert presets["local"].port == 5002  # 既定
    assert presets["local"].coalition == "blue"  # 既定
    assert presets["local"].radios == ((30.0, "fm"),)


def test_each_frequency_can_override_its_mod(tmp_path):
    path = write(
        tmp_path,
        "presets:\n"
        "  - name: mixed\n"
        "    host: h\n"
        "    freqs: [248.22, {freq: 30.0, mod: fm}]\n"
        "    mod: am\n",
    )

    preset = load_presets(path)["mixed"]

    assert preset.radios == ((248.22, "am"), (30.0, "fm"))
    assert preset.freq_label == "248.220 AM / 30.000 FM"


def test_hot_reload(tmp_path):
    path = write(tmp_path, VALID)
    assert "fox3" in load_presets(path)

    path.write_text("presets:\n  - name: only\n    host: h\n    freqs: [1.0]\n", encoding="utf-8")

    assert set(load_presets(path)) == {"only"}


def test_password_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FOX3_PASSWORD", "hunter2")
    path = write(
        tmp_path,
        "presets:\n  - name: fox3\n    host: h\n    freqs: [248.22]\n    password_env: FOX3_PASSWORD\n",
    )

    assert load_presets(path)["fox3"].password == "hunter2"


def test_missing_password_env_is_explicit(tmp_path, monkeypatch):
    monkeypatch.delenv("NOPE_PASSWORD", raising=False)
    path = write(
        tmp_path,
        "presets:\n  - name: fox3\n    host: h\n    freqs: [248.22]\n    password_env: NOPE_PASSWORD\n",
    )

    with pytest.raises(PresetError, match="NOPE_PASSWORD"):
        load_presets(path)


@pytest.mark.parametrize(
    "body, needle",
    [
        ("presets:\n  - name: a\n    host: h\n    freqs: [248.22]\n    typo: 1\n", "知らないキー"),
        ("presets:\n  - name: a\n    host: h\n    freqs: [99999]\n", "範囲外"),
        ("presets:\n  - name: a\n    host: h\n    freqs: [1, 2, 3]\n", "2 つまで"),
        ("presets:\n  - name: a\n    host: h\n    freqs: []\n", "freqs が空"),
        ("presets:\n  - name: a\n    freqs: [248.22]\n", "host が無い"),
        ("presets:\n  - name: a\n    host: h\n    freqs: [248.22]\n    mod: usb\n", "am か fm"),
        ("presets:\n  - name: a\n    host: h\n    freqs: [248.22]\n  - name: a\n    host: g\n    freqs: [1]\n", "重複"),
    ],
)
def test_bad_entries(tmp_path, body, needle):
    with pytest.raises(PresetError, match=needle):
        load_presets(write(tmp_path, body))


def test_broken_yaml(tmp_path):
    with pytest.raises(PresetError, match="読めない"):
        load_presets(write(tmp_path, "presets: [\n"))


def test_missing_file(tmp_path):
    with pytest.raises(PresetError, match="が無い"):
        load_presets(tmp_path / "nope.yaml")
