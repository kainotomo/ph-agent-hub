#!/usr/bin/env bash
# =============================================================================
# Development/test only — generate a throwaway keypair for the SSH target.
# The keys are gitignored and never committed.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KEY_DIR="$SCRIPT_DIR/keys"
KEY="$KEY_DIR/id_ed25519"

if ! command -v ssh-keygen >/dev/null 2>&1; then
    echo "ssh-keygen is required to generate the test key" >&2
    exit 1
fi

mkdir -p "$KEY_DIR"
chmod 0700 "$KEY_DIR"

if [ -f "$KEY" ] && [ -f "$KEY.pub" ]; then
    echo "Test key already exists: $KEY"
    exit 0
fi

if [ -f "$KEY" ] && [ ! -f "$KEY.pub" ]; then
    ssh-keygen -y -f "$KEY" > "$KEY.pub"
    chmod 0644 "$KEY.pub"
    echo "Derived public key: $KEY.pub"
    exit 0
fi

ssh-keygen -t ed25519 -N "" -C "ph-agent-hub workspace test" -f "$KEY"
chmod 0600 "$KEY"
chmod 0644 "$KEY.pub"

echo
echo "Generated test keypair:"
echo "  private: $KEY"
echo "  public:  $KEY.pub"
echo
echo "The private key is gitignored. Paste its contents into the Hub's"
echo "Account Settings -> Remote workspaces -> Add key dialog."
