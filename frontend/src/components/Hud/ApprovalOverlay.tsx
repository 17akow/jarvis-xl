// Approval overlay (Phase 7 Task 3): presents the SAME pendingApproval /
// respondToApproval from useJarvisSession -- the identical request-ID-bound
// WS round trip the plain ChatWindow uses (backend/api/approval.py).
// The HUD only adds prominence (a centered overlay); it never introduces a
// second approval path. Voice already speaks this prompt from inside
// useJarvisSession's onApprovalRequest handler -- this component presents,
// never replaces, that spoken channel.

import type { WSApprovalRequestMessage } from "../../api/types";

interface ApprovalOverlayProps {
  approval: WSApprovalRequestMessage["data"];
  onRespond: (approved: boolean) => void;
}

export function ApprovalOverlay({ approval, onRespond }: ApprovalOverlayProps) {
  return (
    <div className="absolute inset-0 z-20 flex items-center justify-center bg-black/60 backdrop-blur-sm">
      <div className="w-full max-w-md rounded-lg border border-hud-warn bg-hud-panel-2 p-5 shadow-2xl">
        <p className="mb-1 font-hud-mono text-xs tracking-wide text-hud-warn uppercase">
          Approval Required
        </p>
        <p className="mb-1 text-sm font-medium text-hud-text">{approval.title}</p>
        <p className="mb-2 text-xs text-hud-text-dim">{approval.reason}</p>
        {approval.detail && (
          <p className="mb-3 break-all rounded bg-hud-bg-2 p-2 font-hud-mono text-[11px] text-hud-text-faint">
            {approval.detail}
          </p>
        )}
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => onRespond(true)}
            className="flex-1 rounded bg-hud-warn px-3 py-2 text-xs font-semibold text-hud-bg"
          >
            Approve
          </button>
          <button
            type="button"
            onClick={() => onRespond(false)}
            className="flex-1 rounded border border-hud-warn px-3 py-2 text-xs font-semibold text-hud-warn"
          >
            Deny
          </button>
        </div>
      </div>
    </div>
  );
}
