// Typed wrapper around the /ws streaming chat endpoint. This is the
// chat UI's primary transport — postChat() in client.ts remains as the
// non-streaming REST fallback, sharing the same backend orchestration
// (backend/api/chat_service.py), not a duplicate. It never asks an
// approval question (see backend/api/routes.py's build_chat_router
// docstring for why), so approval handling below is WS-only.
//
// Browser WebSocket clients cannot set custom headers on the handshake
// request, so the correlation ID is appended as a `?correlation_id=`
// query parameter instead — backend/api/middleware.py falls back to
// reading it from there specifically for "websocket" scopes. This
// connection's correlation ID doubles as its conversation-memory
// session key on the backend for as long as it stays open (see
// backend/api/routes.py's build_ws_router docstring).

import { generateCorrelationId } from "./correlationId";
import type {
  ApprovalResponseMessage,
  ChatWSRequest,
  WSApprovalRequestMessage,
  WSAudioLevelMessage,
  WSDoneMessage,
  WSErrorMessage,
  WSLiveStateMessage,
  WSLiveTranscriptMessage,
  WSServerMessage,
  WSSessionMessage,
  WSSpeakRequestMessage,
  WSStartMessage,
  WSToolResultMessage,
} from "./types";

const WS_URL = "ws://127.0.0.1:8000/ws";

// Where the durable session id is remembered across app restarts (Phase 3).
// The backend mints the id; the client only stores and re-sends it, so that
// reopening the app tomorrow continues the same conversation.
const SESSION_STORAGE_KEY = "jarvis.session_id";

export interface ChatSocketHandlers {
  onStart?: (data: WSStartMessage["data"]) => void;
  onToken: (text: string) => void;
  onDone: (data: WSDoneMessage["data"]) => void;
  onError: (data: WSErrorMessage["data"]) => void;
  onApprovalRequest: (data: WSApprovalRequestMessage["data"]) => void;
  onToolResult: (data: WSToolResultMessage["data"]) => void;
  onSession?: (data: WSSessionMessage["data"]) => void;
  // Phase 7.1: real per-band amplitude while the backend plays a
  // speak_request out loud, and a marker for when it's done.
  onAudioLevel?: (data: WSAudioLevelMessage["data"]) => void;
  onSpeechDone?: () => void;
  // Phase 8: transcripts + coarse state from an active Live session.
  onLiveTranscript?: (data: WSLiveTranscriptMessage["data"]) => void;
  onLiveState?: (data: WSLiveStateMessage["data"]) => void;
  onClose?: () => void;
}

/** Read the persisted durable session id, tolerating environments where
 * localStorage is unavailable (returns null rather than throwing). */
function readStoredSession(): string | null {
  try {
    return localStorage.getItem(SESSION_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** Persist the backend-minted session id for the next launch. */
function persistSession(sessionId: string): void {
  try {
    localStorage.setItem(SESSION_STORAGE_KEY, sessionId);
  } catch {
    // No durable storage (private mode, etc.) — the session still works for
    // this connection; it just won't be resumed after a restart.
  }
}

export class ChatSocket {
  readonly correlationId: string;
  private socket: WebSocket | null = null;

  constructor(private readonly handlers: ChatSocketHandlers) {
    this.correlationId = generateCorrelationId();
  }

  connect(): Promise<void> {
    return new Promise((resolve, reject) => {
      // Re-send the stored durable session id (if any) so the backend
      // resumes the same conversation; omit it on a first-ever launch and
      // the backend mints a new one, returned in the `session` message.
      const storedSession = readStoredSession();
      const params = new URLSearchParams({ correlation_id: this.correlationId });
      if (storedSession) params.set("session_id", storedSession);
      const socket = new WebSocket(`${WS_URL}?${params.toString()}`);

      socket.addEventListener("open", () => resolve(), { once: true });
      socket.addEventListener(
        "error",
        () => reject(new Error("WebSocket connection failed.")),
        { once: true },
      );
      socket.addEventListener("message", (event: MessageEvent<string>) => {
        this.handleMessage(event.data);
      });
      socket.addEventListener("close", () => {
        this.handlers.onClose?.();
      });

      this.socket = socket;
    });
  }

  sendChat(message: string): void {
    const request: ChatWSRequest = { type: "chat", data: { message } };
    this.send(request);
  }

  /** Answers a pending approval_request. `requestId` must be the id from
   * the approval_request being answered (2B2 Task 0B) — the server binds
   * the approval to that exact request and rejects a mismatched/stale id
   * as no-answer (fail secure). Sending this with no approval pending is
   * rejected by the server as an INVALID_MESSAGE error, not a crash.
   */
  sendApprovalResponse(approved: boolean, requestId: string): void {
    const response: ApprovalResponseMessage = {
      type: "approval_response",
      data: { approved, request_id: requestId },
    };
    this.send(response);
  }

  /** Requests the backend synthesize AND play `text` aloud (Phase 7.1) --
   * the caller (useJarvisSession) only decides WHETHER to call this,
   * gated by the voice-out toggle exactly as the old POST /synthesize
   * call was. */
  sendSpeakRequest(text: string, language: string | null): void {
    const request: WSSpeakRequestMessage = { type: "speak_request", data: { text, language } };
    this.send(request);
  }

  close(): void {
    this.socket?.close();
    this.socket = null;
  }

  private send(
    message:
      | ChatWSRequest
      | ApprovalResponseMessage
      | WSSpeakRequestMessage,
  ): void {
    if (this.socket?.readyState !== WebSocket.OPEN) {
      throw new Error("ChatSocket is not connected.");
    }
    this.socket.send(JSON.stringify(message));
  }

  private handleMessage(raw: string): void {
    let message: WSServerMessage;
    try {
      message = JSON.parse(raw) as WSServerMessage;
    } catch {
      return; // Malformed frame -- ignore rather than crash the UI.
    }

    switch (message.type) {
      case "session":
        // Persist the durable session id so the next launch resumes it.
        persistSession(message.data.session_id);
        this.handlers.onSession?.(message.data);
        break;
      case "start":
        this.handlers.onStart?.(message.data);
        break;
      case "token":
        this.handlers.onToken(message.data.text);
        break;
      case "done":
        this.handlers.onDone(message.data);
        break;
      case "error":
        this.handlers.onError(message.data);
        break;
      case "approval_request":
        this.handlers.onApprovalRequest(message.data);
        break;
      case "tool_result":
        this.handlers.onToolResult(message.data);
        break;
      case "audio_level":
        this.handlers.onAudioLevel?.(message.data);
        break;
      case "speech_done":
        this.handlers.onSpeechDone?.();
        break;
      case "live_transcript":
        this.handlers.onLiveTranscript?.(message.data);
        break;
      case "live_state":
        this.handlers.onLiveState?.(message.data);
        break;
      default:
        // Forward-compatible: a message `type` this client doesn't
        // recognize yet is ignored here rather than crashing the UI —
        // see backend/api/ws_protocol.py's docstring for why this
        // matters. Verified still true after adding approval_request
        // above, per this phase's explicit instruction to check, not
        // just assume.
        break;
    }
  }
}
