// The HUD: the cinematic primary view. A VIEW ONLY -- every region below
// either reads an existing GET surface (polled via usePoll) or drives off
// the exact same useJarvisSession() state the plain ChatWindow uses. No new
// write path, no new authority: chat goes through session.sendUserText ->
// ChatSocket.sendChat, approvals through session.respondToApproval ->
// ChatSocket.sendApprovalResponse, exactly as ChatWindow.tsx already does.
//
// LAYOUT (Phase 12): the core is no longer a panel among panels. It fills
// the frame and everything else floats over it — telemetry down the sides,
// conversation along the bottom. The reason is not decoration: the owner
// talks to Jarvis without touching anything now, so the thing the screen
// must convey at a glance is whether it is listening, thinking or
// speaking. That belongs in the middle at full size, not in a box.
//
// The side rails DISAPPEAR below 1024px rather than compressing. Fixed
// 236px and 300px columns against a narrow window left the middle about
// seventy pixels wide: the state label wrapped down the screen a word at
// a time and the conversation became a vertical sliver, while the core it
// was all arranged around was completely hidden behind the panels. On a
// small window the core and the conversation ARE the interface; telemetry
// is what you widen the window for.
//
// Panels sit on translucent glass with a backdrop blur so the core's glow
// reads THROUGH them, which is what makes the layers feel like one
// instrument rather than widgets on a wallpaper.

import { fetchRecentAuditEntries } from "../../api/audit";
import { fetchHealth } from "../../api/health";
import { fetchKnowledgeSummary } from "../../api/knowledge";
import { fetchRecentFacts } from "../../api/memory";
import { fetchPendingNotifications, fetchWorkflows } from "../../api/workflows";
import { useJarvisSession } from "../../hooks/useJarvisSession";
import { usePoll } from "../../hooks/usePoll";
import { ApprovalOverlay } from "./ApprovalOverlay";
import { AuditPanel } from "./AuditPanel";
import { AutomationPanel } from "./AutomationPanel";
import { ConversationPanel } from "./ConversationPanel";
import { HudFrame } from "./HudFrame";
import { JarvisCore, type CoreMode } from "./JarvisCore";
import { KnowledgePanel } from "./KnowledgePanel";
import { MemoryPanel } from "./MemoryPanel";
import { StatusBar } from "./StatusBar";
import { VitalsPanel } from "./VitalsPanel";
import { VoiceDock } from "./VoiceDock";

const HEALTH_POLL_MS = 5000;
const ACTIVITY_POLL_MS = 8000;

/** What the core is doing, in one value.
 *
 * Order matters and is not arbitrary: speaking wins over listening because
 * the backend briefly reports both while a reply starts, and showing
 * "listening" over the top of Jarvis's own voice would be a lie about who
 * is talking. */
function coreMode(speaking: boolean, listening: boolean, sending: boolean): CoreMode {
  if (speaking) return "speaking";
  if (listening) return "listening";
  if (sending) return "thinking";
  return "dormant";
}

const MODE_LABEL: Record<CoreMode, string> = {
  dormant: 'STANDBY — SAY "HEY JARVIS"',
  listening: "LISTENING",
  thinking: "PROCESSING",
  speaking: "SPEAKING",
};

export function Hud({
  onSwitchToPlain,
  onSwitchToCowork,
}: {
  onSwitchToPlain: () => void;
  onSwitchToCowork: () => void;
}) {
  const session = useJarvisSession();

  const { data: health } = usePoll(fetchHealth, HEALTH_POLL_MS);
  const { data: workflows } = usePoll(fetchWorkflows, ACTIVITY_POLL_MS);
  const { data: notifications } = usePoll(fetchPendingNotifications, ACTIVITY_POLL_MS);
  const { data: facts } = usePoll(fetchRecentFacts, ACTIVITY_POLL_MS);
  const { data: knowledge } = usePoll(fetchKnowledgeSummary, ACTIVITY_POLL_MS);
  const { data: auditEntries } = usePoll(() => fetchRecentAuditEntries(20), ACTIVITY_POLL_MS);

  const mode = coreMode(session.speaking, session.listening, session.sending);

  return (
    <div className="relative flex h-screen flex-col overflow-hidden bg-hud-bg font-sans text-hud-text">
      {/* The core, full-bleed behind everything. */}
      <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
        <div className="aspect-square h-[92%] max-h-[92vh] max-w-[92vw]">
          <JarvisCore mode={mode} levelsRef={session.levelsRef} />
        </div>
      </div>

      {/* Corner brackets + scanlines: the frame the instrument sits in. */}
      <HudFrame />

      <StatusBar
        connected={session.connected}
        health={health}
        onSwitchToPlain={onSwitchToPlain}
        onSwitchToCowork={onSwitchToCowork}
      />

      <div className="relative z-10 grid flex-1 grid-cols-1 gap-4 overflow-hidden p-4 lg:grid-cols-[220px_minmax(0,1fr)_260px] 2xl:grid-cols-[260px_minmax(0,1fr)_320px]">
        {session.pendingApproval && (
          <ApprovalOverlay
            approval={session.pendingApproval}
            onRespond={session.respondToApproval}
          />
        )}

        <div className="hidden flex-col gap-3 overflow-y-auto lg:flex">
          <VitalsPanel health={health} />
          <KnowledgePanel summary={knowledge} />
          <MemoryPanel facts={facts} />
        </div>

        {/* Centre column: nothing but the state label at the top and the
            conversation at the bottom, so the core is never covered. */}
        <div className="flex min-w-0 flex-col justify-between">
          <p className="text-center font-hud-mono text-[11px] tracking-[0.32em] whitespace-nowrap text-hud-accent/80">
            {MODE_LABEL[mode]}
          </p>
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
            <div className="h-44 shrink-0">
              <ConversationPanel messages={session.messages} />
            </div>
            <VoiceDock session={session} />
          </div>
        </div>

        <div className="hidden flex-col gap-3 overflow-y-auto lg:flex">
          <AutomationPanel workflows={workflows} notifications={notifications} />
          <AuditPanel entries={auditEntries} />
        </div>
      </div>

      {session.error && (
        <p className="relative z-10 border-t border-hud-border bg-hud-bg/80 px-4 py-1 text-xs text-hud-bad">
          {session.error}
        </p>
      )}
    </div>
  );
}
