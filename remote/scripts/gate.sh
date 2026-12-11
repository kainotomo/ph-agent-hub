#!/usr/bin/env bash
# =============================================================================
# Issue #693 validation gate
# =============================================================================
# Runs the automated Go tests, then the five musts against a disposable
# Ubuntu 24.04 machine (a Docker container by default) and writes a transcript.
#
#   ./scripts/gate.sh                 # fresh Ubuntu container on :2222
#   ./scripts/gate.sh --fast          # skip the >180s handle proof
#   PHUB_E2E_SSH_TARGET=dev@vm ...
#   PHUB_E2E_SSH_KEY=... PHUB_E2E_KNOWN_HOSTS=... PHUB_E2E_ROOT=... \
#       ./scripts/gate.sh             # an existing disposable VM
#
# The transcript is written to remote/dist/gate-transcript-*.txt.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REMOTE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$REMOTE_DIR/.." && pwd)"
DIST="$REMOTE_DIR/dist"
TMP="$(mktemp -d)"
CONTAINER="phub-remote-gate-$$"
IMAGE="phub-remote-gate:$$"
GATE_PORT="${PHUB_GATE_PORT:-2222}"
LONG="${PHUB_E2E_LONG:-1}"
CREATED_CONTAINER=0
BIN="$DIST/phub-remote-linux-amd64"

mkdir -p "$DIST"
TRANSCRIPT="${PHUB_GATE_TRANSCRIPT:-$DIST/gate-transcript-$(date +%Y%m%d-%H%M%S).txt}"

exec > >(tee "$TRANSCRIPT") 2>&1

run() {
  echo
  echo "\$ $*"
  "$@"
}

cleanup() {
  if [ "$CREATED_CONTAINER" = "1" ]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT

echo "=== phub-remote validation gate (#693) ==="
echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "repo: $REPO_ROOT"
echo "transcript: $TRANSCRIPT"

if [ "${1:-}" = "--fast" ]; then
  LONG=0
fi

echo
echo "--- build and unit/escape tests ---"
run bash -c "cd '$REMOTE_DIR' && CGO_ENABLED=0 go build -trimpath -o '$BIN' ./cmd/phub-remote"
run file "$BIN"
run bash -c "cd '$REMOTE_DIR' && go test -race ./..."

if [ -n "${PHUB_E2E_SSH_TARGET:-}" ]; then
  TARGET="$PHUB_E2E_SSH_TARGET"
  PORT="${PHUB_E2E_SSH_PORT:-22}"
  KEY="${PHUB_E2E_SSH_KEY:?PHUB_E2E_SSH_KEY is required for an existing target}"
  KH="${PHUB_E2E_KNOWN_HOSTS:?PHUB_E2E_KNOWN_HOSTS is required for an existing target}"
  TARGET_ROOT="${PHUB_E2E_ROOT:-/home/dev/workspace}"
  echo
  echo "--- existing disposable target: $TARGET:$PORT ---"
  run ssh -T -i "$KEY" -p "$PORT" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$KH" \
    -o GlobalKnownHostsFile=/dev/null -o LogLevel=ERROR \
    "$TARGET" 'uname -a; cat /etc/os-release; id'
  run bash -c "cat '$BIN' | ssh -T -i '$KEY' -p '$PORT' -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$KH' -o GlobalKnownHostsFile=/dev/null -o LogLevel=ERROR '$TARGET' 'cat > /tmp/phub-remote && chmod 0755 /tmp/phub-remote && /tmp/phub-remote install --prefix ~/.local/bin'"
else
  echo
  echo "--- building disposable Ubuntu 24.04 target ---"
  run docker build \
    --build-arg BASE_IMAGE="${PHUB_GATE_BASE_IMAGE:-ubuntu:24.04}" \
    -t "$IMAGE" -f "$REPO_ROOT/infrastructure/ssh-test/Dockerfile" \
    "$REPO_ROOT/infrastructure/ssh-test"
  run ssh-keygen -t ed25519 -N "" -f "$TMP/id" -C phub-remote-gate
  run docker run -d --rm --name "$CONTAINER" \
    -p "127.0.0.1:$GATE_PORT:22" \
    -e AUTHORIZED_KEYS_SRC=/run/ssh-test/authorized_keys.pub \
    -v "$TMP/id.pub:/run/ssh-test/authorized_keys.pub:ro" \
    "$IMAGE"
  CREATED_CONTAINER=1
  TARGET="dev@127.0.0.1"
  PORT="$GATE_PORT"
  KEY="$TMP/id"
  KH="$TMP/known_hosts"
  TARGET_ROOT="/home/dev/workspace"
  for _ in $(seq 1 60); do
    if ssh-keyscan -p "$PORT" 127.0.0.1 > "$KH" 2>/dev/null && [ -s "$KH" ]; then
      break
    fi
    sleep 1
  done
  [ -s "$KH" ] || { echo "target sshd did not start" >&2; exit 1; }
  chmod 600 "$KH"
  run docker exec -u dev "$CONTAINER" mkdir -p /home/dev/workspace
  run docker exec "$CONTAINER" sh -c 'uname -a; cat /etc/os-release; ss -ltnp'
  run docker cp "$BIN" "$CONTAINER:/tmp/phub-remote"
  run docker exec "$CONTAINER" chmod 0755 /tmp/phub-remote
  run docker exec -u dev "$CONTAINER" /tmp/phub-remote install --prefix /home/dev/.local/bin
  run docker exec -u dev "$CONTAINER" sh -c 'test -x ~/.local/bin/phub-remote && ls -l ~/.local/bin/phub-remote && cat ~/.local/state/ph-agent-hub/install.json'
  run docker exec "$CONTAINER" sh -c 'ss -ltnp'
  run docker exec "$CONTAINER" sh -c 'ps -eo pid,user,args | grep -v grep | grep phub-remote || true'
  run ssh -T -i "$KEY" -p "$PORT" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$KH" \
    -o GlobalKnownHostsFile=/dev/null -o LogLevel=ERROR \
    "$TARGET" 'id -u; ~/.local/bin/phub-remote --version'
fi

echo
echo "--- Go stdio protocol proof ---"
run bash -c "cd '$REMOTE_DIR' && PHUB_REMOTE_BIN='$BIN' go test -tags=e2e ./e2e/... -run 'TestStdioMusts|TestProtocolRefused' -v"

if [ "$LONG" = "1" ]; then
  echo
  echo "--- >180s handle proof ---"
  run bash -c "cd '$REMOTE_DIR' && PHUB_REMOTE_BIN='$BIN' PHUB_E2E_LONG=1 go test -tags=e2e ./e2e/... -run TestLongRunning -v -timeout 260s"
fi

echo
echo "--- SSH five-must proof ---"
run bash -c "cd '$REMOTE_DIR' && PHUB_E2E_SSH_TARGET='$TARGET' PHUB_E2E_SSH_PORT='$PORT' PHUB_E2E_SSH_KEY='$KEY' PHUB_E2E_KNOWN_HOSTS='$KH' PHUB_E2E_ROOT='$TARGET_ROOT' go test -tags=e2e ./e2e/... -run TestSSHMusts -v"

echo
echo "--- install/uninstall as a non-root user ---"
run ssh -T -i "$KEY" -p "$PORT" -o IdentitiesOnly=yes -o BatchMode=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$KH" \
  -o GlobalKnownHostsFile=/dev/null -o LogLevel=ERROR \
  "$TARGET" 'id -u; ~/.local/bin/phub-remote uninstall --force; test ! -e ~/.local/bin/phub-remote && echo uninstalled'
if [ "$CREATED_CONTAINER" = "1" ]; then
  run docker cp "$BIN" "$CONTAINER:/tmp/phub-remote-reinstall"
  run docker exec "$CONTAINER" chmod 0755 /tmp/phub-remote-reinstall
  run docker exec -u dev "$CONTAINER" /tmp/phub-remote-reinstall install --prefix /home/dev/.local/bin
else
  run bash -c "cat '$BIN' | ssh -T -i '$KEY' -p '$PORT' -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$KH' -o GlobalKnownHostsFile=/dev/null -o LogLevel=ERROR '$TARGET' 'cat > /tmp/phub-remote-reinstall && chmod 0755 /tmp/phub-remote-reinstall && /tmp/phub-remote-reinstall install --prefix ~/.local/bin'"
fi

if [ "$CREATED_CONTAINER" = "1" ]; then
  echo
  echo "--- no new listener / no daemon ---"
  run docker exec "$CONTAINER" sh -c 'ss -ltnp'
  run docker exec "$CONTAINER" sh -c 'ps -eo pid,user,args | grep -v grep | grep phub-remote || true'
fi

echo
echo "=== gate commands completed; inspect the transcript for PASS/FAIL ==="
echo "environment: $(uname -a)"
echo "transcript: $TRANSCRIPT"
