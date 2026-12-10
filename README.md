# srs-bridge

SRS（DCS のラジオ）で流れている音声を、Discord の VC に流すボット。

SRS サーバに「聴くだけのクライアント」として直結するので、ゲーム PC も仮想オーディオケーブルも要らない。
ゲーム PC で DCS を飛ばしている間、Linux コンテナ 1 個がその周波数を聴いて Discord に中継する。

## できること

- `/presets` … 接続先プリセットの一覧
- `/connect <name>` … 選んだ SRS サーバに繋ぐ
- `/disconnect` … SRS から切る（VC には残る）
- `/join [channel]` … VC に入って流し始める（省略すると実行者と同じ VC）
- `/leave` … VC から抜ける
- `/tune <freq1> [freq2] [mod]` … 聞く周波数を変える（最大 2 つ、MHz 指定）
- `/status` … 接続・受信パケット数・最後に音が来た時刻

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
    freqs: [248.22, 120.3]
    mod: am              # am | fm
    # password_env: FOX3_EAM_PASSWORD   # サーバが EAM 有効なら .env の変数名を指す
```

パスワードの実体は yaml に書かない（リポジトリに残るため）。`.env` に置いて `password_env` から参照する。

## Discord 側の用意

1. Discord Developer Portal で bot を作り、`DISCORD_TOKEN` を `.env` に書く（チャットには貼らない）
2. OAuth2 URL 生成で `bot` + `applications.commands` を付けて招待（権限は Connect / Speak があれば足りる）
3. `GUILD_ID` を入れておくとスラッシュコマンドが即座に出る（無いとグローバル反映で最大 1 時間）

## 音の扱い

- SRS の音声は 16 kHz モノラル・40 ms の Opus。デコーダを 48 kHz で開き、Discord の 48 kHz ステレオに詰め直す。
- 固定ゲイン（既定 +6 dB）とソフトリミッタ（天井 -3 dBFS）だけ通す。AGC は入れていない
  （無音時にノイズが持ち上がるため）。
- 2 周波数を選ぶとそのまま足し算になる。片方だけ鳴っていれば実質そのまま聞こえる。

## 制限（先に知っておくこと）

- 流れるのは**送信側の生の声**。SRS のラジオ効果（フィルタ・ノイズ）は受信側クライアントが付けるので、
  ブリッジ経由は素の声になる。
- 暗号化キー付きの周波数は聴けない。
- ボットは SRS のクライアント一覧に `SRS_NAME` で出る（消す設定は SRS 側に無い）。
- 遅延は 100〜300 ms くらい。会話の相槌には向かない。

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

## 開発

```bash
uv sync
OPUS_LIB=/path/to/libopus.so.0 uv run python -m pytest -q   # libopus が ldconfig にあるなら OPUS_LIB は不要
PYTHONPATH= uv run python bot.py
```

`requirements.txt` は `uv export --no-hashes --no-emit-project -o requirements.txt` で作る（手で編集しない）。
