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
RUN apt-get update && apt-get install -y --no-install-recommends \
    libnss3 libnspr4 libdbus-1-3 \
    libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
    libxcomposite1 libxdamage1 libxrandr2 libgbm1 libasound2 libatspi2.0-0 \
    libx11-6 libx11-xcb1 libxcb1 libxfixes3 libxext6 \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir --timeout=1000 --retries=5 -r requirements.txt

RUN playwright install chromium && playwright install-deps chromium 2>/dev/null || true

COPY app ./app

ENV SESSION_TTL_SECONDS=300 \
    SNAPSHOT_MAX_CHARS=8000 \
    MAX_SESSIONS=8 \
    PORT=8100

EXPOSE 8100

# Single process on purpose: sessions live in this process's memory, so a
# multi-worker deployment would split the session table.
CMD ["python", "-m", "app.main"]
