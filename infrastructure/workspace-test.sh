#!/usr/bin/env bash
# =============================================================================
# Development/test only — start/stop the disposable SSH target.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.workspace-test.yml)
KEY_DIR="$SCRIPT_DIR/ssh-test/keys"
PRIVATE_KEY="$KEY_DIR/id_ed25519"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REMOTE_DIR="$REPO_ROOT/remote"
DIST_BIN="$REMOTE_DIR/dist/phub-remote-linux-amd64"
HELPER_VERSION="${PHUB_REMOTE_VERSION:-0.3.0}"

usage() {
    cat <<'EOF'
Usage: ./workspace-test.sh <command>

Commands:
  up       Generate the test key if needed, build/start ssh-target and
           install the current phub-remote helper on it
  helper   Rebuild and reinstall phub-remote on the running ssh-target
  stop     Stop ssh-target (keeps the container)
  down     Stop and remove only ssh-target (the rest of the stack is untouched)
  status   Show ssh-target status
  logs     Follow ssh-target logs
  key      Print the private-key and public-key paths

The target is reachable from the backend container as ssh-target:22 with
user "dev" and workspace "/workspace". No host port is published.
EOF
}

running_compose() {
    "${COMPOSE[@]}" "$@"
}

target_container() {
    running_compose ps -q ssh-target
}

build_helper() {
    echo "building phub-remote $HELPER_VERSION"
    mkdir -p "$REMOTE_DIR/dist"
    local build_cmd=(
        env CGO_ENABLED=0 go build -trimpath
        -ldflags "-s -w -X github.com/kainotomo/ph-agent-hub/remote/internal/version.Version=$HELPER_VERSION"
        -o "$DIST_BIN" ./cmd/phub-remote
    )
    if command -v go >/dev/null 2>&1; then
        (cd "$REMOTE_DIR" && "${build_cmd[@]}")
        return
    fi
    if docker image inspect golang:1.27 >/dev/null 2>&1; then
        docker run --rm -v "$REMOTE_DIR":/src -w /src golang:1.27 \
            sh -c "CGO_ENABLED=0 go build -trimpath -ldflags '-s -w -X github.com/kainotomo/ph-agent-hub/remote/internal/version.Version=$HELPER_VERSION' -o dist/phub-remote-linux-amd64 ./cmd/phub-remote"
        return
    fi
    if [ -f "$DIST_BIN" ]; then
        echo "Go is unavailable; using the existing $DIST_BIN"
        return
    fi
    echo "warning: Go and the golang:1.27 image are unavailable and no built helper exists." >&2
    echo "         Build it first (cd remote && make dist) or install Go." >&2
    return 1
}

wait_for_target() {
    local cid health i
    cid="$(target_container)"
    if [ -z "$cid" ]; then
        echo "warning: ssh-target container not found; cannot install the helper" >&2
        return 1
    fi
    for i in $(seq 1 60); do
        health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || true)"
        if [ "$health" = "healthy" ]; then
            return 0
        fi
        sleep 1
    done
    echo "warning: ssh-target did not become healthy; helper not installed" >&2
    return 1
}

install_helper() {
    local cid
    build_helper || return 1
    wait_for_target || return 1
    cid="$(target_container)"
    docker cp "$DIST_BIN" "$cid:/tmp/phub-remote"
    # docker cp creates a root-owned file; the SSH user only needs to read and
    # execute the installer.
    docker exec -u root "$cid" chmod 0755 /tmp/phub-remote
    docker exec -u dev "$cid" /tmp/phub-remote install --prefix /home/dev/.local/bin
    docker exec -u dev "$cid" sh -c 'PATH="$HOME/.local/bin:$PATH" phub-remote --version'
}

case "${1:-}" in
    up)
        if [ ! -f "$PRIVATE_KEY" ] || [ ! -f "$PRIVATE_KEY.pub" ]; then
            "$SCRIPT_DIR/ssh-test/generate-key.sh"
        fi
        running_compose up -d --build ssh-target
        install_helper || true
        echo "ssh-target is starting. Test host: ssh-target  user: dev  root: /workspace"
        ;;
    helper)
        install_helper
        ;;
    stop)
        running_compose stop ssh-target
        ;;
    down)
        running_compose rm -f -s ssh-target
        ;;
    status)
        running_compose ps ssh-target
        ;;
    logs)
        running_compose logs -f ssh-target
        ;;
    key)
        echo "private: $PRIVATE_KEY"
        echo "public:  $PRIVATE_KEY.pub"
        ;;
    *)
        usage
        exit 1
        ;;
esac
