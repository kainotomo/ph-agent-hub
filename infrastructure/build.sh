#!/usr/bin/env bash
# =============================================================================
# PH Agent Hub — Build & Push Script
# =============================================================================
# Builds backend and frontend Docker images and pushes them to the registry.
#
# Usage:
#   ./build.sh                    # Build + push with tag from package.json
#   ./build.sh -t v1.2.3          # Override the tag
#   ./build.sh --no-push          # Build only, skip registry push
#   ./build.sh --no-cache         # Disable Docker layer cache (clean build)
#   ./build.sh --no-push --no-cache  # Combine overrides
#
# Prerequisites:
#   - Docker installed and running
#   - Logged into the registry (docker login)
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# ── Configuration ──────────────────────────────────────────────────────────
REGISTRY="phalouvas"           # Docker Hub user or full registry URL
BACKEND_IMAGE="${REGISTRY}/ph-agent-hub-backend"
FRONTEND_IMAGE="${REGISTRY}/ph-agent-hub-frontend"
# Issue #783 — the browser worker image (interactive browser tool).
BROWSER_WORKER_IMAGE="${REGISTRY}/ph-agent-hub-browser-worker"

# ── Auto-detect version from package.json ──────────────────────────────────
APP_VERSION="$(grep '"version"' "${PROJECT_DIR}/frontend/package.json" | head -1 | sed 's/.*"version": *"\(.*\)".*/\1/')"
echo "Detected app version: ${APP_VERSION}"

# Issue #659 — stamp the commit into the backend image so exports can name
# the build.  Empty when building outside a git checkout.
GIT_COMMIT="$(git -C "${PROJECT_DIR}" rev-parse --short HEAD 2>/dev/null || true)"
echo "Detected git commit: ${GIT_COMMIT:-unknown}"

# ── Defaults (production-first) ────────────────────────────────────────────
TAG="${APP_VERSION:-latest}"   # Auto-tag from package.json, fallback: latest
PUSH=true                       # Push by default; --no-push to skip
NO_CACHE=""                     # Use cache by default; --no-cache to opt out

# ── Help ───────────────────────────────────────────────────────────────────
usage() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  -t, --tag TAG       Override the image tag (default: auto-detected from package.json)
  --no-push           Build images but skip pushing to registry
  --no-cache          Disable Docker layer cache (clean build)
  -h, --help          Show this help
EOF
  exit 0
}

# ── Parse arguments ────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    -t|--tag) TAG="$2"; shift 2 ;;
    --no-push) PUSH=false; shift ;;
    --no-cache) NO_CACHE="--no-cache"; shift ;;
    -h|--help) usage ;;
    *) echo "Unknown option: $1"; usage ;;
  esac
done

# Issue #697 — pin the phub-remote release whose Linux binaries are baked into
# the backend image (the hub pushes that build to workspace hosts).  Resolved
# after -t parsing so an overridden tag selects its own release; the image tag
# may carry a leading "v" (the documented `./build.sh -t v1.2.3`).  This
# defaults to the canonical v-prefixed release tag, while the Dockerfile also
# accepts the corresponding bare tag (e.g. 4.1.2) when that is the one that was
# published.  Set PHUB_REMOTE_VERSION= (empty) to build an image without helper
# artifacts.
PHUB_REMOTE_VERSION="${PHUB_REMOTE_VERSION-v${TAG#v}}"
echo "Detected helper release: ${PHUB_REMOTE_VERSION:-none}"

# Issue #719 — preflight the helper release BEFORE the first docker build.
# Without it the missing-assets failure only surfaces inside the builder stage
# of `docker build`, a minute of apt-get/pip output away from the actionable
# message.  The probe is a hint, not the authority: backend/Dockerfile repeats
# the same lookup inside the image build, so a release published between this
# check and the build still succeeds and a host that cannot reach github.com
# is only warned (see the 404 vs. other-status split below).
#
# Skipped when there is nothing to check: PHUB_REMOTE_VERSION= (the documented
# no-artifacts opt-out) or a host without curl.
if [[ -n "${PHUB_REMOTE_VERSION}" ]] && command -v curl >/dev/null 2>&1; then
  helper_version="${PHUB_REMOTE_VERSION#v}"
  # At most two distinct candidates, in the order the Dockerfile tries them:
  # the tag as supplied, then the other tag form (v-prefixed / bare).
  helper_candidates=""
  for candidate in "${PHUB_REMOTE_VERSION}" "v${helper_version}" "${helper_version}"; do
    case " ${helper_candidates} " in
      *" ${candidate} "*) continue ;;
    esac
    helper_candidates="${helper_candidates:+${helper_candidates} }${candidate}"
  done
  helper_tried=""
  for candidate in ${helper_candidates}; do
    helper_tried="${helper_tried:+${helper_tried} and }'${candidate}'"
  done
  echo "Helper release candidates: ${helper_tried}"

  helper_found=""
  helper_unconfirmed=""
  for candidate in ${helper_candidates}; do
    # Probe the HTTP status instead of curl's exit status: a 403 rate limit or
    # a 5xx says nothing about whether the assets are published, and must not
    # be reported as "not published".
    helper_status="$(curl -sS -o /dev/null -w '%{http_code}' \
      --connect-timeout 5 --max-time 10 \
      "https://github.com/kainotomo/ph-agent-hub/releases/download/${candidate}/SHA256SUMS" \
      2>/dev/null || true)"
    case "${helper_status:-000}" in
      200) helper_found="${candidate}"; break ;;
      404) : ;;
      *) helper_unconfirmed="${helper_unconfirmed:+${helper_unconfirmed}, }${candidate} (HTTP ${helper_status:-000})" ;;
    esac
  done

  if [[ -n "${helper_found}" ]]; then
    echo "Helper release assets found: ${helper_found}"
  elif [[ -n "${helper_unconfirmed}" ]]; then
    echo "WARNING: could not confirm the phub-remote helper assets for '${PHUB_REMOTE_VERSION}' (${helper_unconfirmed})." >&2
    echo "WARNING: continuing — the Docker build will download them and fail if they are really missing." >&2
  else
    echo "ERROR: no phub-remote helper assets found for release '${PHUB_REMOTE_VERSION}' (tried ${helper_tried})." >&2
    echo "The Remote Helper Release workflow may still be running after the tag push." >&2
    echo "Check: gh run list --repo kainotomo/ph-agent-hub --workflow remote-release.yml" >&2
    echo "Or publish them: gh workflow run remote-release.yml --repo kainotomo/ph-agent-hub -f tag=${helper_version}" >&2
    echo "Or rebuild without helper artifacts: PHUB_REMOTE_VERSION= ./build.sh" >&2
    exit 1
  fi
fi

# ── Build backend ──────────────────────────────────────────────────────────
echo "========================================"
echo " Building backend: ${BACKEND_IMAGE}:${TAG}"
echo "========================================"
docker build ${NO_CACHE} \
  --build-arg "GIT_COMMIT=${GIT_COMMIT}" \
  --build-arg "PHUB_REMOTE_VERSION=${PHUB_REMOTE_VERSION}" \
  -t "${BACKEND_IMAGE}:${TAG}" \
  -t "${BACKEND_IMAGE}:latest" \
  -f "${PROJECT_DIR}/backend/Dockerfile" \
  "${PROJECT_DIR}/backend"

# ── Build frontend ─────────────────────────────────────────────────────────
echo ""
echo "========================================"
echo " Building frontend: ${FRONTEND_IMAGE}:${TAG}"
echo "========================================"
docker build ${NO_CACHE} \
  -t "${FRONTEND_IMAGE}:${TAG}" \
  -t "${FRONTEND_IMAGE}:latest" \
  -f "${PROJECT_DIR}/frontend/Dockerfile.prod" \
  "${PROJECT_DIR}/frontend"

# ── Build browser worker (Issue #783) ──────────────────────────────────────
echo ""
echo "========================================"
echo " Building browser worker: ${BROWSER_WORKER_IMAGE}:${TAG}"
echo "========================================"
docker build ${NO_CACHE} \
  -t "${BROWSER_WORKER_IMAGE}:${TAG}" \
  -t "${BROWSER_WORKER_IMAGE}:latest" \
  -f "${PROJECT_DIR}/browser_worker/Dockerfile" \
  "${PROJECT_DIR}/browser_worker"

# ── Push ───────────────────────────────────────────────────────────────────
if $PUSH; then
  echo ""
  echo "========================================"
  echo " Pushing images to ${REGISTRY} ..."
  echo "========================================"
  docker push "${BACKEND_IMAGE}:${TAG}"
  docker push "${FRONTEND_IMAGE}:${TAG}"
  docker push "${BROWSER_WORKER_IMAGE}:${TAG}"
  if [ "${TAG}" != "latest" ]; then
    docker push "${BACKEND_IMAGE}:latest"
    docker push "${FRONTEND_IMAGE}:latest"
    docker push "${BROWSER_WORKER_IMAGE}:latest"
    echo ""
    echo "Done — pushed tags '${TAG}' and 'latest' (app version: ${APP_VERSION})."
  else
    echo ""
    echo "Done — pushed tag 'latest'."
  fi
else
  echo ""
  echo "Done — images built with tag '${TAG}' (push skipped with --no-push)."
fi
