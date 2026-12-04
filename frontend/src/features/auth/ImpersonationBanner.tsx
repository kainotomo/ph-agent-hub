// =============================================================================
// PH Agent Hub — ImpersonationBanner (Issue #679)
// =============================================================================
// Global, fixed warning strip shown while an administrator is impersonating a
// user.  The session lives only in memory: a reload restores the admin.
// =============================================================================

import { useEffect, useState } from "react";
import { Alert, Button, Space, Typography } from "antd";
import { useAuth } from "../../providers/AuthProvider";

const COUNTDOWN_INTERVAL_MS = 30_000;

function formatRemaining(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

export function ImpersonationBanner() {
  const { impersonation, stopImpersonation } = useAuth();
  const [remainingMs, setRemainingMs] = useState(0);

  useEffect(() => {
    if (!impersonation) {
      return;
    }
    const update = () => {
      setRemainingMs(Math.max(0, impersonation.expiresAt - Date.now()));
    };
    update();
    const timer = window.setInterval(update, COUNTDOWN_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [impersonation]);

  if (!impersonation) {
    return null;
  }

  const { actor, target } = impersonation;

  return (
    <div
      data-testid="impersonation-banner"
      role="status"
      aria-live="polite"
      style={{
        position: "fixed",
        top: 0,
        left: 0,
        right: 0,
        zIndex: 2000,
      }}
    >
      <Alert
        type="warning"
        banner
        showIcon
        message={
          <Space size={8} wrap>
            <Typography.Text strong>
              Impersonating {target.display_name} ({target.email})
            </Typography.Text>
            <Typography.Text>
              Started by {actor.display_name} · Reload ends this session ·
              Auto-ends in {formatRemaining(remainingMs)}
            </Typography.Text>
          </Space>
        }
        action={
          <Button
            danger
            size="small"
            onClick={() => void stopImpersonation()}
          >
            Exit impersonation
          </Button>
        }
      />
    </div>
  );
}

export default ImpersonationBanner;
