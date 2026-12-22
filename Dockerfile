FROM ghcr.io/astral-sh/uv:0.13.5-python3.13-trixie-slim

ENV PYTHONUNBUFFERED=1 \
    UV_NO_DEV=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

# libopus0 だけ要る。PCM を直接渡すので ffmpeg は使わない。
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依存だけを先に入れて、コードの変更でレイヤーを作り直さない
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY srs ./srs
COPY bot.py ./

ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "bot.py"]
