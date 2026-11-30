# RootBot reference deployment image: the framework plus the
# music bot example. Built locally only (see compose.yml);
# nothing in this repo pushes an image to a registry.
FROM python:3.12-slim

# ffmpeg converts every audio stream the voice pipeline plays
# (without it the bot stops at RB-E005); curl is the music
# example's Lavalink stream fetcher.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY examples ./examples
COPY config.example.json ./
RUN pip install --no-cache-dir ".[music]"

ENV PYTHONUNBUFFERED=1

# The bot itself. Configuration arrives by environment and by
# the /app/data volume (see compose.yml): ROOT_TOKEN,
# LAVALINK_PASSWORD, ROOTBOT_CONFIG.
CMD ["python", "-m", "examples.musicbot.musicbot", "serve"]
