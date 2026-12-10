# syntax=docker/dockerfile:1

ARG PYTHON_VERSION=3.14

########## Build Stage ##########
FROM python:${PYTHON_VERSION}-slim AS build

WORKDIR /usr/src/app

# Install system deps for building (git: python-telegram-bot git dependency)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    git \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Install locked Python deps into /usr/src/app/.venv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

########## Runtime Stage ##########
FROM python:${PYTHON_VERSION}-slim

# Install yt-dlp and gallery-dl via pip, ffmpeg for audio extraction
# yt-dlp: installed from master (not a pinned release) because scraper tools
# need fast turnaround when platforms change their APIs. Rebuilding the image
# picks up fixes within hours instead of waiting for a release. The tradeoff
# is no reproducibility, but this bot breaks when extractors go stale, so
# staying current outweighs pinning.
# gallery-dl: pinned to 1.32.22. History: the old 1.32.4 pin (Aug 2026)
# protected against the 1.32.9+ TikTok 403 regression, but TikTok's anti-bot
# then moved on and started blocking the OLD version instead. Retested
# 2026-12-10 on 12 log-sourced TikTok URLs: 1.32.4 extracted 0/12 (403 on
# every live post) while 1.32.22 extracted 10/12 and really downloaded 8/10
# (2 failures = deleted/private account, identical on both versions).
# Always retest TikTok before bumping this pin.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "yt-dlp[default,curl-cffi] @ https://github.com/yt-dlp/yt-dlp/archive/master.tar.gz" "gallery-dl==1.32.22"

# Deno JS runtime for yt-dlp YouTube extraction
COPY --from=denoland/deno:latest --chmod=755 /usr/bin/deno /usr/bin/deno

WORKDIR /usr/src/app

# Copy locked deps (.venv) from build stage
COPY --from=build /usr/src/app/.venv /usr/src/app/.venv

# venv first on PATH: python/pytest/gallery-dl resolve to the venv,
# yt-dlp falls through to the system install above
ENV PATH="/usr/src/app/.venv/bin:$PATH"

# Copy application code
COPY src/ ./src/
COPY scripts/ ./scripts/

# Run as non-root
RUN useradd --create-home appuser

# Create download, log, and cache directories with correct ownership
RUN mkdir -p /tmp/bot-downloads /usr/src/app/logs /usr/src/app/data \
    && chown -R appuser:appuser /tmp/bot-downloads /usr/src/app/logs /usr/src/app/data

# Ensure appuser can write to working directory
RUN chown appuser:appuser /usr/src/app

USER appuser

CMD ["python", "src/bot.py"]
