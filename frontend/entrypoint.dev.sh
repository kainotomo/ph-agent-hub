#!/bin/sh
# Keep the dev container's node_modules in sync with the bind-mounted
# package.json / package-lock.json (the anonymous volume outlives rebuilds).
set -eu

if [ ! -f /app/package.json ] || [ ! -f /app/package-lock.json ]; then
  echo "[entrypoint] package files missing; starting with existing node_modules" >&2
  exec "$@"
fi

STAMP=/app/node_modules/.dep-stamp
HASH=$(cat /app/package.json /app/package-lock.json | sha256sum | cut -d' ' -f1)

if [ "$(cat "$STAMP" 2>/dev/null || true)" != "$HASH" ]; then
  echo "[entrypoint] frontend dependencies out of sync with package-lock.json — running npm ci"
  if npm ci --no-audit --no-fund; then
    printf '%s\n' "$HASH" > "$STAMP"
  elif [ -x /app/node_modules/.bin/vite ]; then
    echo "[entrypoint] WARNING: npm ci failed; starting with the existing node_modules (may be stale)" >&2
  else
    echo "[entrypoint] ERROR: npm ci failed and node_modules is empty" >&2
    exit 1
  fi
fi

exec "$@"
