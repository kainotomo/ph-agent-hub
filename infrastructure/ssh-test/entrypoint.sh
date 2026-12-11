#!/usr/bin/env bash
# =============================================================================
# Development/test only — prepare and run the disposable SSH target.
# =============================================================================
set -euo pipefail

SSH_USER="${SSH_USER:-dev}"
AUTHORIZED_KEYS_SRC="${AUTHORIZED_KEYS_SRC:-/run/ssh-test/authorized_keys.pub}"
WORKSPACE="${WORKSPACE:-/workspace}"

if ! getent passwd "$SSH_USER" >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash "$SSH_USER"
fi

install -d -m 0700 -o "$SSH_USER" -g "$SSH_USER" "/home/$SSH_USER/.ssh"
install -d -m 0755 "$WORKSPACE"
chown "$SSH_USER:$SSH_USER" "$WORKSPACE"

if [ ! -f "$AUTHORIZED_KEYS_SRC" ]; then
    echo "ssh-test: missing $AUTHORIZED_KEYS_SRC." >&2
    echo "ssh-test: run ./generate-key.sh and start with ../workspace-test.sh up." >&2
    exit 1
fi

install -m 0600 -o "$SSH_USER" -g "$SSH_USER" \
    "$AUTHORIZED_KEYS_SRC" "/home/$SSH_USER/.ssh/authorized_keys"

mkdir -p /run/sshd
chmod 0755 /run/sshd

# Ensure the host keys exist even if the image build did not generate them.
ssh-keygen -A >/dev/null

cat >/etc/ssh/sshd_config.d/99-phagent-test.conf <<EOF
Port 22
ListenAddress 0.0.0.0
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
AllowUsers $SSH_USER
EOF

echo "ssh-test: sshd listening on 0.0.0.0:22 for $SSH_USER (workspace: $WORKSPACE)"
exec /usr/sbin/sshd -D -e
