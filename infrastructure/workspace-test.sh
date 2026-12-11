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

usage() {
    cat <<'EOF'
Usage: ./workspace-test.sh <command>

Commands:
  up       Generate the test key if needed, build and start ssh-target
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

case "${1:-}" in
    up)
        if [ ! -f "$PRIVATE_KEY" ] || [ ! -f "$PRIVATE_KEY.pub" ]; then
            "$SCRIPT_DIR/ssh-test/generate-key.sh"
        fi
        running_compose up -d --build ssh-target
        echo "ssh-target is starting. Test host: ssh-target  user: dev  root: /workspace"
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
