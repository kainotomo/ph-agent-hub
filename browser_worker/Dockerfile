# =============================================================================
# PH Agent Hub — Browser Worker (Issue #783)
# =============================================================================
# Owns the stateful headless Chromium contexts behind the interactive browser
# tool.  Kept out of the backend image on purpose: Chromium memory growth,
# crashes and the browser's network position stay in this container, and this
# container is attached ONLY to the browser-net network (no route to mariadb,
# redis or minio).
# =============================================================================

FROM python:3.14-slim

WORKDIR /app

# Runtime libraries Chromium needs (headless shell).
#
# fontconfig + a couple of font families are NOT optional: with a font-less
# image Chromium is missing when it first lays out a page, and the renderer
# dies — ``POST /sessions`` then fails with
# ``TargetClosedError: Browser.new_context: Target page, context or browser
# has been closed``, which the hub reports as HTTP 500.  ``playwright
# install-deps`` would pull those in, but it is a moving target; listing the
# packages keeps the image reproducible.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libnss3 libnspr4 libdbus-1-3 \
    libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
    libxcomposite1 libxdamage1 libxrandr2 libgbm1 libasound2 libatspi2.0-0 \
    libx11-6 libx11-xcb1 libxcb1 libxfixes3 libxext6 \
    fontconfig fonts-liberation fonts-dejavu-core \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir --timeout=1000 --retries=5 -r requirements.txt

# Chromium goes to a fixed path OUTSIDE /root/.cache on purpose: the production
# compose file runs this container with read_only: true and a tmpfs on
# /root/.cache, which would hide a browser installed there.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install chromium

COPY app ./app

ENV SESSION_TTL_SECONDS=300 \
    SNAPSHOT_MAX_CHARS=8000 \
    MAX_SESSIONS=8 \
    PORT=8100

EXPOSE 8100

# Single process on purpose: sessions live in this process's memory, so a
# multi-worker deployment would split the session table.
CMD ["python", "-m", "app.main"]
