FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# libopus0 だけ要る。PCM を直接渡すので ffmpeg は使わない。
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && python -c "import davey, discord; print('davey', davey.__version__, 'discord.py', discord.__version__)"

COPY srs ./srs
COPY bot.py ./

CMD ["python", "bot.py"]
