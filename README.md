[![Certified AI Slop Pro Max](https://narusenia.github.io/ai-slop-badge/badges/ai-slop-deluxe.svg)](https://narusenia.github.io/ai-slop-badge/)

# SRS-BridgeChan

SRS（DCS のラジオ）で流れている音声を、Discord の VC に流すボット。

SRS サーバに「聴くだけのクライアント」として直結するので、ゲーム PC も仮想オーディオケーブルも要らない。
ゲーム PC で DCS を飛ばしている間、Linux コンテナ 1 個がその周波数を聴いて Discord に中継する。
SRS のクライアント名は既定で `SRS-BridgeChan`（`.env` の `SRS_NAME` で変えられる）。

## できること

- `/presets` … 接続先プリセットの一覧
- `/connect <name>` … 選んだ SRS サーバに繋ぐ
- `/disconnect` … SRS から切る（VC には残る）
- `/join [channel]` … VC に入って流し始める（省略すると実行者と同じ VC）
- `/leave` … VC から抜ける
- `/tune <ch> [freq] [mod]` … ch1 / ch2 を 1 つずつ設定する（ch ごとに AM/FM）
- `/test` … 1 秒だけ確認音を鳴らす（SRS と関係なく音が出るかを見る）
- `/fx <off|band|srs>` … ラジオ風エフェクト（既定 srs）
- `/status` … 接続・VoIP・周波数・エフェクト・受信数・バッファ・VC の状態（DAVE / mute / latency）
- `/who` … どの周波数に誰が同調しているか（SRS のクライアント一覧から）

### 周波数の決め方

`/tune` はチャンネル単位で、もう片方に触らない。

```
/tune ch1 248.22            # ch1 を 248.220 AM に（ch2 はそのまま）
/tune ch2 30.0 fm           # ch2 を 30.000 FM に
/tune ch1                   # freq を省くと ch1 を空ける
```

AM と FM を同時に聞ける（SRS の radio は枠なので、片方が空なら詰めて送る）。

### エフェクト

`/fx` で音の作りを 3 段階に切り替える。

- `srs`（既定）… SRS の受信側に寄せた音。270 Hz ハイパス + 4500 Hz ローパス + 圧縮（3:1 / makeup +6 dB）。
  小さい声が持ち上がり、大きい声が詰まる。ノイズは入れていない
- `band` … バンドパスだけ（圧縮なし）
- `off` … 素の声

エフェクトを掛けると低域が落ちて小さく聞こえるので、`SRS_GAIN_DB` を +3 ほど上げると丁度いい。

### VC のテキストチャットから

スラッシュコマンドは**VC に付いてるテキストチャットからもそのまま使える**。
`/join` は引数を省くと「実行者が今いる VC」に入るので、VC のチャットから `/join` すればその VC に来る。

## 置き方

```bash
cp .env.example .env          # DISCORD_TOKEN を書く
cp presets.example.yaml presets.yaml
docker compose up -d --build
```

`presets.yaml` はデプロイ先のファイルをコンテナに read-only で見せている。編集したら `/connect` し直せば反映される
（毎回読み直すので、コンテナの作り直しは要らない）。

```yaml
presets:
  - name: fox3
    host: 192.168.0.20
    port: 5002
    coalition: blue      # red | blue（サーバで Coalition security が ON のとき効く）
    freqs: [248.22, {freq: 30.0, mod: fm}]
    mod: am              # 素の数値に付く既定
    # password_env: FOX3_EAM_PASSWORD   # サーバが EAM 有効なら .env の変数名を指す
```

`freqs` は `248.22` のような数値（`mod` を使う）と `{freq: 30.0, mod: fm}` の混在で書ける。

パスワードの実体は yaml に書かない（リポジトリに残るため）。`.env` に置いて `password_env` から参照する。

## Discord 側の用意

1. Discord Developer Portal で bot を作り、`DISCORD_TOKEN` を `.env` に書く（チャットには貼らない）
2. OAuth2 URL 生成で `bot` + `applications.commands` を付けて招待（権限は Connect / Speak があれば足りる）
3. `GUILD_ID` を入れておくとスラッシュコマンドが即座に出る（無いとグローバル反映で最大 1 時間）

## 設定（.env）

| 変数 | 既定 | 意味 |
|---|---|---|
| `DISCORD_TOKEN` | — | bot のトークン（必須） |
| `GUILD_ID` | — | 入れるとスラッシュコマンドが即時反映 |
| `SRS_NAME` | `SRS-BridgeChan` | SRS のクライアント一覧に出る名前 |
| `SRS_DEFAULT_PRESET` | — | 起動時に繋ぐプリセット名（空なら未接続で待つ） |
| `SRS_GAIN_DB` | `6` | 掛けるゲイン（dB） |
| `SRS_CEILING` | `0.708` | リミッタの天井（-3 dBFS） |
| `SRS_FX` | `srs` | 起動時のエフェクト（`off` / `band` / `srs`） |
| `SRS_SELF_DEAF` | `1` | VC に入るとき deafen するか |
| `OPUS_LIB` | — | libopus が ldconfig に無いときの `.so` のパス |
| `SRS_DEBUG` | — | `1` で discord.py の MLS / voice の DEBUG ログ |
| `SRS_STACKDUMP` | — | `1` で 15 秒ごとに全スレッドのスタックを出す |

## 音の扱い

- SRS の音声は 16 kHz モノラル・40 ms の Opus。デコーダを 48 kHz で開き、Discord の 48 kHz ステレオに詰め直す。
- ch1 と ch2 はそのまま足し算になる。片方だけ鳴っていれば実質そのまま、同時なら混ざる。
- そのあと **`/fx` のエフェクト → 固定ゲイン（既定 +6 dB） → ソフトリミッタ（天井 -3 dBFS）** の順に通す。
  `srs`（既定）はバンドパス + 圧縮なので、小さい声が持ち上がって詰まって聞こえる。

## 制限（先に知っておくこと）

- 流れるのは**送信側の生の声**。SRS クライアントが受信側で付けているラジオ効果（ARC-210 相当の歪みや
  プリアンプ）はブリッジ経由では付かない。代わりに `/fx srs` でこちらの帯域制限と圧縮を掛けている。
- 暗号化キー付きの周波数は聴けない（`encKey` が合わない）。
- ボットは SRS のクライアント一覧に `SRS_NAME`（既定 `SRS-BridgeChan`）で出る。消す設定は SRS 側に無い。
- 遅延は 100〜300 ms くらい。会話の相槌には向かない。
- DAVE（音声 E2EE）の VC でも鳴るように discord.py の穴を埋めている（下の「DAVE について」）。

## 動かないとき

まず Discord 抜きで SRS 側だけ確かめる：

```bash
uv run python tools/probe.py --preset fox3 --seconds 30
```

- パケット 0 件 → SRS サーバの画面のクライアント一覧に `SRS_NAME` が出ているか見る。出ていなければ SYNC が届いていない
  （host/port、ファイアウォール）。
- 接続は出るのにパケット 0 件 → その周波数で誰も送っていないか、暗号化されているか、coalition が合っていない。
- `libopus を開けない` → コンテナなら `libopus0` が入っているか（Dockerfile で入る）。手元の Python で試すときは
  `OPUS_LIB=/path/to/libopus.so.0` を指す。
- `/join` が「VC に入れなかった（TimeoutError）」→ だいたい次のどれか。
  - ボットに Connect / Speak 権限がない（チャンネルの権限を上書きで外していることが多い）
  - コンテナを作り直した直後で、Discord 側にまだ古い voice state が残っている
    （コードは繋ぐ前に `change_voice_state(channel=None)` で消してから 1 回だけ再試行する）
  - 同じボットが別の場所（別コンテナ・別ホスト）から VC に居る
- **VC に居るのに誰にも聞こえない** → まず `[audio]` ログの `peak_max` と `sent` を見る。
  `peak_max` が 0 なら無音を作っている。`sent` が増えて `udp_err=0` なら送信はしている。
  そのうえで無音なら **DAVE（音声の E2EE）** を疑う。DAVE のチャンネルでは MLS で暗号化された
  音しか通らず、discord.py は `dave_session` が ready でないと平文を送ってしまう（＝全員に捨てられる）。
  ログの `dave=N/ready|wait` が `wait` のままなら、
    1. サーバー設定で音声のエンドツーエンド暗号化を切る
    2. `SRS_SELF_DEAF=0` で入り直す（deafen 中はグループに入れてもらえない環境がある）
    3. `[vc] DAVE が ready にならない` が出続けるなら、その旨を残す

## 開発

```bash
uv sync
OPUS_LIB=/path/to/libopus.so.0 uv run python -m pytest -q   # libopus が ldconfig にあるなら OPUS_LIB は不要
PYTHONPATH= uv run python bot.py
```

`requirements.txt` は `uv export --no-hashes --no-emit-project -o requirements.txt` で作る（手で編集しない）。

### DAVE（音声 E2EE）について

Discord は DAVE 対応の VC で MLS 暗号化された音しか通さない。discord.py 2.7.1 は
`process_welcome` / `process_commit` のあとの `prepare_transition()` と、op 22 での
`execute_transition()` を davey に投げていないため、そのままだと `dave_session.ready` が
False のまま平文を送ってしまい、**VC には居るのに誰にも聞こえない**。
`bot.py::patch_dave_transitions()` でその 2 つを補っている（上流が直れば不要）。

## License

MIT。`LICENSE` を見てください。
