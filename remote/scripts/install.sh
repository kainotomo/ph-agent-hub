#!/usr/bin/env bash
# =============================================================================
# phub-remote — user-local installer (no root, no service)
# =============================================================================
# Downloads the release artifact for this machine, verifies it against
# SHA256SUMS and runs `phub-remote install`.  Pin a release with
# PHUB_REMOTE_VERSION=v4.0.0; override the download root with
# PHUB_REMOTE_BASE_URL (useful for a local artifact directory).
# =============================================================================
set -euo pipefail

VERSION="${PHUB_REMOTE_VERSION:-latest}"
PREFIX="${PREFIX:-$HOME/.local/bin}"

case "$(uname -s)" in
  Linux) ;;
  *) echo "install.sh: only Linux is supported by this walking skeleton" >&2; exit 1 ;;
esac
case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  *) echo "install.sh: unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac

if [ -n "${PHUB_REMOTE_BASE_URL:-}" ]; then
  BASE_URL="$PHUB_REMOTE_BASE_URL"
elif [ "$VERSION" = "latest" ]; then
  BASE_URL="https://github.com/kainotomo/ph-agent-hub/releases/latest/download"
else
  BASE_URL="https://github.com/kainotomo/ph-agent-hub/releases/download/$VERSION"
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
BIN="phub-remote-linux-$ARCH"

echo "downloading $BASE_URL/$BIN"
curl -fsSL "$BASE_URL/$BIN" -o "$TMP/$BIN"
curl -fsSL "$BASE_URL/SHA256SUMS" -o "$TMP/SHA256SUMS"

(
  cd "$TMP"
  if ! grep -E "[[:space:]]$BIN$" SHA256SUMS >/dev/null 2>&1; then
    echo "install.sh: SHA256SUMS does not list $BIN" >&2
    exit 1
  fi
  grep -E "[[:space:]]$BIN$" SHA256SUMS | sha256sum -c -
)

chmod 0755 "$TMP/$BIN"
exec "$TMP/$BIN" install --prefix "$PREFIX" "$@"
