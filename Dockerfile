# ---------- stage 1: YouTube PO-token helper (optional, build never fails because of it) ----------
FROM node:20-bookworm-slim AS pot
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /out && ( \
      git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /src \
      && cd /src/server && npm ci --no-audit --no-fund && npx tsc \
      && mkdir -p /out/build && cp -r build/. /out/build/ \
      && cp -r node_modules /out/node_modules && cp package.json /out/ \
    ) || echo ">>> PO-token helper build skipped (bot still works without it)"

# ---------- stage 2: the bot ----------
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno = JavaScript runtime that yt-dlp needs to solve YouTube's signature challenge
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
# Node + PO-token helper (makes YouTube's "web" clients work from datacenter IPs)
COPY --from=pot /usr/local/bin/node /usr/local/bin/node
COPY --from=pot /out /opt/pot

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Always pull the NEWEST (nightly) yt-dlp on every build — old yt-dlp = fake "video unavailable" / block errors.
# Change the number below (or use "Clear build cache & deploy") to force a refresh.
ARG YTDLP_REFRESH=2
RUN pip install -U --pre "yt-dlp[default]"

COPY bot.py .
RUN mkdir -p /tmp/downloads

CMD ["python", "bot.py"]
