// Wire types matching backend/api/schemas.py exactly — the response
// envelope shape follows docs/API_SPECIFICATION.md §6.

export interface ApiResponse<T> {
  success: boolean;
  data: T;
  metadata: Record<string, unknown>;
  message: string | null;
}

export interface ChatRequest {
  message: string;
}

export interface ChatResponse {
  message: string;
  correlation_id: string;
}

export interface HealthResponse {
  status: string;
  services: Record<string, string>;
}

// WS protocol (backend/api/ws_protocol.py) — a small envelope
// {"type": ..., "data": {...}}. 2A predicted a future mid-request
// approval question could be added without breaking clients that
// switch on `type` and ignore ones they don't recognize; 2A2 is that
// addition (ApprovalRequestMessage/ApprovalResponseMessage below) and
// required zero changes to this envelope shape or to ChatSocket's
// "ignore unknown types" default case in ws.ts -- confirming it held.

export interface ChatWSRequest {
  type: "chat";
  data: { message: string };
}

export interface ApprovalResponseMessage {
  type: "approval_response";
  // request_id must echo the approval_request being answered (2B2 Task 0B):
  // the backend rejects a mismatched/stale id as no-answer (fail secure).
  data: { approved: boolean; request_id: string };
}

// Phase 7.1: requests the backend synthesize AND play `text` aloud
// through the system's own audio output, replacing the old client-side
// POST /synthesize + local <audio> playback flow. The client only
// decides WHETHER to send this -- gated by the voice-out toggle exactly
// as before; nothing changes about muting.
export interface WSSpeakRequestMessage {
  type: "speak_request";
  data: { text: string; language: string | null };
}

// live_start/live_stop (Phase 8) were removed in Phase 12 along with the
// Gemini Live subsystem behind them -- nothing could start a session once
// the HUD's Live button went, and the always-on loop's follow-up window
// and barge-in now give hands-free continuous conversation on the ordinary
// governed path. The SERVER-sent live_state/live_transcript below stay:
// they were always shared with that loop rather than owned by Live
// sessions, so the names are historical but the messages are live.

export type WSClientMessage =
  | ChatWSRequest
  | ApprovalResponseMessage
  | WSSpeakRequestMessage;

// Sent once on connect (Phase 3): the durable session id this connection
// is bound to -- resumed if the client sent a known ?session_id=, else a
// freshly minted one. The client persists it and re-sends it next launch so
// the conversation continues after a restart. Distinct from the correlation
// id (a per-request trace).
export interface WSSessionMessage {
  type: "session";
  data: { session_id: string };
}

export interface WSStartMessage {
  type: "start";
  data: {
    // Set only when this turn proceeded after an approval *timeout*
    // (falling back to the default provider) -- null otherwise,
    // including on an explicit user denial.
    notice: string | null;
  };
}

export interface WSTokenMessage {
  type: "token";
  data: { text: string };
}

export type LLMFinishReason = "complete" | "max_tokens" | "safety" | "other";

export interface WSDoneMessage {
  type: "done";
  data: {
    provider: string;
    usage: { input_tokens: number; output_tokens: number };
    finish_reason: LLMFinishReason;
  };
}

export interface WSErrorMessage {
  type: "error";
  data: { code: string; message: string };
}

// Generalized in 2B (Task 0) so ONE approval prompt serves both the
// provider-switch (2A2) and tool-execution (2B) callers. `kind` says
// which; title/reason/detail are what the prompt renders.
export interface WSApprovalRequestMessage {
  type: "approval_request";
  data: {
    kind: "provider_switch" | "tool_execution";
    title: string;
    reason: string;
    detail: string | null;
    request_id: string;
  };
}

// The TOOLS.md §23 envelope, carried opaquely to the UI (2B /tool demo).
export interface WSToolResultMessage {
  type: "tool_result";
  data: {
    envelope: {
      status: "success" | "error";
      tool: string;
      result?: Record<string, unknown>;
      error?: { type: string; message: string };
      execution_time_ms?: number;
    };
  };
}

// Phase 7.1: 8 real per-band amplitude levels (0.0-1.0), computed from the
// ACTUAL audio chunk currently playing through the backend's system audio
// output -- never a synthesized/decorative value. Sent roughly every
// 100ms while a speak_request is being played.
export interface WSAudioLevelMessage {
  type: "audio_level";
  data: { levels: number[] };
}

// Sent once after the last audio_level for a speak_request -- ends the
// HUD's SPEAKING state, replacing what the removed client-side <audio>
// element's onended event used to signal.
export interface WSSpeechDoneMessage {
  type: "speech_done";
  data: Record<string, never>;
}

// Phase 8: a transcript fragment from a Live session. is_user = the owner's
// speech; otherwise JARVIS's. Shown in the HUD conversation.
export interface WSLiveTranscriptMessage {
  type: "live_transcript";
  data: { text: string; is_user: boolean };
}

// Phase 8: the Live session's coarse state, driving the HUD status line +
// central visualization (audio_level, reused from Phase 7.1, drives the
// fine-grained amplitude).
export interface WSLiveStateMessage {
  type: "live_state";
  data: { state: "listening" | "thinking" | "speaking" | "ended" };
}

export type WSServerMessage =
  | WSSessionMessage
  | WSStartMessage
  | WSTokenMessage
  | WSDoneMessage
  | WSErrorMessage
  | WSApprovalRequestMessage
  | WSToolResultMessage
  | WSAudioLevelMessage
  | WSSpeechDoneMessage
  | WSLiveTranscriptMessage
  | WSLiveStateMessage;
