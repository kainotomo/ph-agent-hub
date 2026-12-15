# =============================================================================
# PH Agent Hub — Backend Dockerfile
# =============================================================================
# Multi-stage build:
#   1. builder — installs all Python dependencies
#   2. final — minimal runtime image with only what's needed
# =============================================================================

# ── Builder stage ──────────────────────────────────────────────────────────
FROM python:3.14-slim AS builder

WORKDIR /app

# Install build dependencies (weasyprint + playwright system deps)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc pkg-config libcairo2-dev libpango1.0-dev \
    libgdk-pixbuf-2.0-dev libffi-dev \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
# Use increased timeout (1000s) and retries for large packages like claude_agent_sdk (~75MB)
# Install from the pin file so an image built today matches one built at review
# time (requirements.txt holds floors only; the `>=` ranges drifted silently).
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --timeout=1000 --retries=5 \
    --user \
    -r requirements.lock

# Issue #697 — bake the pinned phub-remote release into the image so the hub can
# install/update the helper on a workspace without any runtime download.  Both
# architectures are kept; the hub pushes the one that matches the remote host.
# Pass PHUB_REMOTE_VERSION= (empty) to build an image without artifacts — the
# automatic install is then inert and reports helper_artifact_missing.
# The release tag may be v-prefixed (`v4.1.2`) or bare (`4.1.2`): both tag
# forms are accepted and the matching helper release assets are located first.
# Each distinct form is tried, and named in the error, exactly once (Issue
# #719): the candidate list is deduplicated before the download loop, so a
# v-prefixed PHUB_REMOTE_VERSION no longer logs the same URL twice.
ARG PHUB_REMOTE_VERSION=""
RUN set -eux; \
    mkdir -p /opt/phub-remote; \
    if [ -n "${PHUB_REMOTE_VERSION}" ]; then \
        version="${PHUB_REMOTE_VERSION#v}"; \
        base_root="https://github.com/kainotomo/ph-agent-hub/releases/download"; \
        candidates=""; \
        for candidate in "${PHUB_REMOTE_VERSION}" "v${version}" "${version}"; do \
            case " ${candidates} " in *" ${candidate} "*) continue ;; esac; \
            candidates="${candidates:+${candidates} }${candidate}"; \
        done; \
        tried=""; \
        for candidate in ${candidates}; do \
            tried="${tried:+${tried} and }'${candidate}'"; \
        done; \
        chosen=""; \
        for tag in ${candidates}; do \
            if curl -fsSL "${base_root}/${tag}/SHA256SUMS" -o /tmp/phub-remote-SHA256SUMS 2>/dev/null; then \
                chosen="${tag}"; \
                break; \
            fi; \
        done; \
        if [ -z "${chosen}" ]; then \
            echo "ERROR: no phub-remote helper assets found for release '${PHUB_REMOTE_VERSION}' (tried ${tried})." >&2; \
            echo "Publish them with the Remote Helper Release workflow (gh workflow run remote-release.yml -f tag=${version}) or rebuild with PHUB_REMOTE_VERSION= to skip helper artifacts." >&2; \
            exit 1; \
        fi; \
        echo "Using phub-remote release tag: ${chosen}"; \
        base="${base_root}/${chosen}"; \
        cp /tmp/phub-remote-SHA256SUMS /opt/phub-remote/SHA256SUMS; \
        for arch in amd64 arm64; do \
            curl -fsSL "${base}/phub-remote-linux-${arch}" -o "/opt/phub-remote/phub-remote-linux-${arch}"; \
        done; \
        (cd /opt/phub-remote && sha256sum -c SHA256SUMS); \
        printf '%s\n' "${version}" > /opt/phub-remote/VERSION; \
    fi

# ── Final stage ────────────────────────────────────────────────────────────
# Layer-ordering invariant (Issue #717): instructions whose content changes on
# every version bump — above all the phub-remote helper COPY — belong at the
# END of this stage.  Docker's layer cache is a parent-digest chain, so a
# version-dependent layer placed earlier invalidates every instruction below
# it: the apt-get runtime dependencies and the Playwright Chromium browser are
# then rebuilt with new filesystem digests and re-pushed on every release.
FROM python:3.14-slim

WORKDIR /app

# Install runtime system dependencies for:
# - weasyprint (libpango, libcairo, libgdk-pixbuf, libffi)
# - playwright (libnss3, libnspr4, libdbus-1-3, libatk-1.0-0, libatk-bridge2.0-0,
#   libcups2, libdrm2, libxkbcommon0, libxcomposite1, libxdamage1, libxrandr2,
#   libgbm1, libpango-1.0-0, libasound2, libatspi2.0-0)
# - timeout command for code_interpreter
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangocairo-1.0-0 libcairo2 \
    libgdk-pixbuf-2.0-0 libffi8 libnss3 libnspr4 libdbus-1-3 \
    libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
    libxcomposite1 libxdamage1 libxrandr2 libgbm1 libasound2 \
    libatspi2.0-0 libx11-6 libx11-xcb1 libxcb1 libxfixes3 libxext6 \
    coreutils openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Copy only installed packages from builder (avoids build tools in final image)
COPY --from=builder /root/.local /root/.local

# Make sure scripts in .local are usable
ENV PATH=/root/.local/bin:$PATH

# Install Playwright Chromium browser (headless shell)
RUN playwright install chromium && \
    playwright install-deps chromium 2>/dev/null || true

# Copy application code
COPY . .

# Build identity (Issue #659) — the commit is stamped into the image by
# infrastructure/build.sh (the .git directory is not copied into the build
# context), so a session export can name the build that produced it.
ARG GIT_COMMIT=""
ENV GIT_COMMIT=${GIT_COMMIT}

# Issue #697 — the helper artifacts the automatic installer pushes.
# Keep this the LAST filesystem layer: its content changes with every version
# bump, and anything placed below it would be invalidated and re-pushed on
# every release (Issue #717).
COPY --from=builder /opt/phub-remote /opt/phub-remote

EXPOSE 8000

# CMD is overridden in docker-compose.yml:
#   alembic upgrade head && uvicorn src.main:app --host 0.0.0.0 --port 8000
