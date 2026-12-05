FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno = JavaScript runtime that yt-dlp needs for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Always pull the NEWEST yt-dlp on every build (old yt-dlp = fake "video unavailable" errors).
# Change the number below (or use "Clear build cache & deploy") to force a refresh.
ARG YTDLP_REFRESH=1
RUN pip install -U "yt-dlp[default]"

COPY bot.py .
RUN mkdir -p /tmp/downloads

CMD ["python", "bot.py"]
