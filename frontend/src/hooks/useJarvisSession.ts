// The ONE place chat/voice/approval state and logic live (Phase 7). Both
// the plain ChatWindow and the HUD call this SAME hook rather than each
// implementing their own copy of the governed flow -- the HUD is a VIEW,
// and the surest way to guarantee it cannot structurally diverge from the
// correct approval/voice behavior (e.g. accidentally skipping the
// request-ID bind) is for it to run the EXACT SAME CODE, not a careful
// re-implementation. Extracted verbatim from Phase 6/6.1's ChatWindow,
// with no behavior changes.
//
// Only one view is mounted at a time (a toggle, not simultaneous
// rendering -- see App.tsx), so there is always exactly one WS connection.
// Switching views closes the current socket and opens a fresh one; the
// durable session (backend/api/routes.py's session id) is resumed via the
// same persisted-session-id mechanism ws.ts already has, so conversation
// HISTORY survives the toggle even though an in-flight streamed response
// would not.

import { useEffect, useRef, useState, type RefObject } from "react";
import { ChatSocket } from "../api/ws";
import type {
  WSApprovalRequestMessage,
  WSAudioLevelMessage,
  WSDoneMessage,
  WSErrorMessage,
  WSLiveStateMessage,
  WSLiveTranscriptMessage,
  WSSessionMessage,
  WSStartMessage,
  WSToolResultMessage,
} from "../api/types";
import { replyVoiceLanguage } from "../api/voice";
import { fetchPendingNotifications } from "../api/workflows";

// Phase 7.1: matches backend/managers/voice_manager.py's _N_BANDS -- the
// backend always sends exactly this many real per-band levels.
const SPEAKING_BAND_COUNT = 8;

export interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "notice";
  text: string;
  provider?: string;
}

// Phase 6.1: English/Russian auto-detect accurately (the default, "auto").
// Uzbek auto-detection is a genuine, verified faster-whisper limitation
// (see backend/managers/voice_manager.py's module docstring) -- the owner
// picks "uz" explicitly here to FORCE correct decoding when they're about
// to speak it. A plain per-session preference, not persisted across
// restarts: a simple toggle, not a mode system.
export type LanguagePreference = "auto" | "en" | "ru" | "uz";

export interface JarvisSession {
  messages: ChatMessage[];
  sending: boolean;
  connected: boolean;
  error: string | null;
  pendingApproval: WSApprovalRequestMessage["data"] | null;
  languagePref: LanguagePreference;
  setLanguagePref: (value: LanguagePreference) => void;
  /** True while the backend's always-on loop is capturing a spoken
   * command (Phase 11). The microphone lives in the backend now, so this
   * is reported over the WS rather than observed in the browser. */
  listening: boolean;
  correlationId: string | null;
  /** True while a spoken reply is actually playing (Phase 7's SPEAKING
   * status). Real playback state (Phase 7.1): driven by the backend's own
   * audio_level/speech_done WS messages -- the backend IS the one playing
   * the audio now, so this reflects its real state, not a guessed
   * duration. */
  speaking: boolean;
  /** 8 real per-band amplitude levels (0.0-1.0), updated live from the
   * backend's audio_level messages while speaking (Phase 7.1) -- the
   * HUD's central visualization reads this every animation frame to
   * drive a REAL, amplitude-driven animation. A stable ref, not state:
   * updated per WS message, read per animation frame, never triggers a
   * React re-render on its own (same pattern as streamRef). */
  levelsRef: RefObject<number[]>;
  sendUserText: (text: string) => void;
  respondToApproval: (approved: boolean) => void;
}

export function useJarvisSession(): JarvisSession {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [sending, setSending] = useState(false);
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pendingApproval, setPendingApproval] = useState<WSApprovalRequestMessage["data"] | null>(
    null,
  );
  const [languagePref, setLanguagePref] = useState<LanguagePreference>("auto");
  const [correlationId, setCorrelationId] = useState<string | null>(null);
  const socketRef = useRef<ChatSocket | null>(null);
  const streamingMessageId = useRef<string | null>(null);
  // Mirrors the streaming assistant text so onDone can speak the complete
  // response without re-deriving it from React state (Task 3: complete
  // response, not sentence-by-sentence -- text still streams as before).
  const assistantTextRef = useRef("");
  // pendingApproval as a ref too, for the same once-bound-handler reason as
  // languagePrefRef below.
  const pendingApprovalRef = useRef<WSApprovalRequestMessage["data"] | null>(null);
  pendingApprovalRef.current = pendingApproval;
  // The WS handlers below are bound once, on mount (empty effect deps),
  // so speak() reads the language through a ref rather than the
  // `languagePref` STATE -- the state closure would pin the reply voice to
  // whatever was selected when the socket connected, i.e. "auto" forever,
  // since the toggle is almost always changed after connecting.
  const languagePrefRef = useRef<LanguagePreference>("auto");
  languagePrefRef.current = languagePref;
  const notifiedThisSessionRef = useRef(false);
  const [speaking, setSpeaking] = useState(false);
  // The current spoken "turn" — consecutive same-speaker fragments append
  // to one message bubble (like streamed assistant text), a new speaker
  // starts a new one. Reset at each turn boundary.
  const liveTurnRef = useRef<{ id: string; isUser: boolean } | null>(null);
  // Real per-band levels from the backend (Phase 7.1) -- a ref, not state:
  // updated per WS message, read per animation frame, so it never triggers
  // a re-render of its own.
  const levelsRef = useRef<number[]>(new Array(SPEAKING_BAND_COUNT).fill(0));
  const [listening, setListening] = useState(false);

  function addNotice(text: string): void {
    setMessages((prev) => [...prev, { id: crypto.randomUUID(), role: "notice", text }]);
  }

  /** Requests the backend synthesize AND play `text` aloud (Phase 7.1) --
   * playback now happens on the backend via direct system audio output,
   * not a client-side <audio> element. `speaking`/`levelsRef` are driven
   * by the audio_level/speech_done messages this triggers (see the
   * ChatSocket handlers below), not by anything in this function.
   *
   * Unconditional since Phase 12, at the owner's request. Speaking used
   * to be an opt-in checkbox that defaulted OFF, which made the default
   * experience a voice assistant that did not talk unless you found the
   * toggle -- and it applied only to TYPED replies, since a spoken turn
   * is answered out loud by the backend's own loop regardless. Removing
   * it deletes the gap between those two paths rather than papering over
   * it: every reply is now spoken, whichever way it was asked for. */
  function speak(text: string): void {
    if (!socketRef.current) return;
    try {
      // The owner's explicit toggle wins over the last-detected language;
      // "auto" falls back to it. See replyVoiceLanguage's note in
      // api/voice.ts for why the two signals aren't equal -- this is what
      // makes a TYPED Uzbek turn speak in the Uzbek voice, not just a
      // spoken one.
      socketRef.current.sendSpeakRequest(
        text,
        replyVoiceLanguage(languagePrefRef.current, null),
      );
    } catch {
      // Speaking is a nice-to-have, never load-bearing -- the text
      // response is already shown either way; a send failure here (e.g.
      // the socket just closed) should never surface as a user-facing
      // error for a turn that already completed successfully.
    }
  }

  useEffect(() => {
    // React StrictMode double-invokes this effect in dev mode (mount ->
    // cleanup -> mount) specifically to catch bugs like the one this flag
    // fixes: the FIRST socket is deliberately closed by cleanup below
    // while its connect() handshake is still in flight. Per the WebSocket
    // spec, closing a still-CONNECTING socket fires 'error' then 'close'
    // -- so without this guard, that socket's connect().catch() would
    // call setError("Could not connect...") and its onClose would call
    // setConnected(false), landing AFTER the second (real) socket's
    // successful setConnected(true) in unpredictable order. That's the
    // exact bug reported live: the UI showed a connection error even
    // though the second connection had already succeeded. `active` scopes
    // every connection-lifecycle state update to THIS effect invocation,
    // so a superseded socket's late events are inert once cleanup has run
    // -- not just in dev/StrictMode, but for any real socket this effect
    // ever tears down.
    let active = true;
    const socket = new ChatSocket({
      onSession: (_data: WSSessionMessage["data"]) => {
        // Task: voice surfaces pending workflow notifications once per
        // session -- reusing the EXISTING Phase 5 endpoint, no new
        // automation logic. Only once.
        if (notifiedThisSessionRef.current) return;
        notifiedThisSessionRef.current = true;
        void fetchPendingNotifications().then((items) => {
          if (items.length === 0) return;
          const summary =
            items.length === 1
              ? "By the way, one workflow notification needs your attention. Check the app for details."
              : `By the way, ${items.length} workflow notifications need your attention. Check the app for details.`;
          addNotice(summary);
          speak(summary);
        });
      },
      onStart: (data: WSStartMessage["data"]) => {
        if (data.notice) {
          addNotice(data.notice);
        }
        assistantTextRef.current = "";
        const id = crypto.randomUUID();
        streamingMessageId.current = id;
        setMessages((prev) => [...prev, { id, role: "assistant", text: "" }]);
      },
      onToken: (text) => {
        const id = streamingMessageId.current;
        if (!id) return;
        assistantTextRef.current += text;
        setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, text: m.text + text } : m)));
      },
      onDone: (data: WSDoneMessage["data"]) => {
        const id = streamingMessageId.current;
        if (id) {
          setMessages((prev) =>
            prev.map((m) => (m.id === id ? { ...m, provider: data.provider } : m)),
          );
        }
        streamingMessageId.current = null;
        setSending(false);
        // Text has already streamed progressively as usual; voice speaks
        // the complete response once it's done (Task 3's chosen tradeoff
        // -- sentence-by-sentence adds real complexity for marginal
        // latency gain here).
        speak(assistantTextRef.current);
      },
      onError: (data: WSErrorMessage["data"]) => {
        streamingMessageId.current = null;
        setSending(false);
        setPendingApproval(null);
        setError(`${data.code}: ${data.message}`);
      },
      onApprovalRequest: (data: WSApprovalRequestMessage["data"]) => {
        setPendingApproval(data);
        // The visual prompt is ALWAYS shown regardless of voice mode
        // (Task 4: never bypass the approval UI just because input was
        // voice) -- this is an ADDITIONAL spoken channel, not a
        // replacement.
        speak(`${data.title}. ${data.reason}. Say yes or no, or use the buttons.`);
      },
      onToolResult: (data: WSToolResultMessage["data"]) => {
        setSending(false);
        setPendingApproval(null);
        const env = data.envelope;
        if (env.status === "success") {
          addNotice(`✓ ${env.tool}: ${JSON.stringify(env.result)}`);
        } else {
          addNotice(`✗ ${env.tool} refused/failed — ${env.error?.type}: ${env.error?.message}`);
        }
      },
      // Phase 7.1: the backend is the one actually playing audio now --
      // `speaking` and the levels the HUD's visualization reads come from
      // its own real-time reporting, not a client-side <audio> element.
      //
      // These arrive every 100ms while a reply plays (voice_manager.py's
      // _CHUNK_MS). The levels go into a REF rather than state for that
      // reason: ten re-renders a second of a HUD full of panels, during
      // exactly the seconds the core wants the main thread, is a cost
      // with nothing to show for it. (setSpeaking(true) while already
      // true is free -- React compares eagerly and skips the render.)
      onAudioLevel: (data: WSAudioLevelMessage["data"]) => {
        levelsRef.current = data.levels;
        setSpeaking(true);
      },
      onSpeechDone: () => {
        levelsRef.current = new Array(SPEAKING_BAND_COUNT).fill(0);
        setSpeaking(false);
      },
      // A spoken transcript fragment. Consecutive fragments from the same
      // speaker accrue into one message bubble; a speaker change (or a
      // turn boundary, which resets liveTurnRef) starts a new one.
      onLiveTranscript: (data: WSLiveTranscriptMessage["data"]) => {
        const role: ChatMessage["role"] = data.is_user ? "user" : "assistant";
        const current = liveTurnRef.current;
        if (current && current.isUser === data.is_user) {
          const id = current.id;
          setMessages((prev) =>
            prev.map((m) => (m.id === id ? { ...m, text: m.text + data.text } : m)),
          );
        } else {
          const id = crypto.randomUUID();
          liveTurnRef.current = { id, isUser: data.is_user };
          setMessages((prev) => [...prev, { id, role, text: data.text }]);
        }
      },
      // Where the backend's always-on voice loop is in its turn. It
      // reports through `live_state` because Phase 9 chose to reuse that
      // message rather than invent a parallel one -- "waiting to be
      // spoken to" is the same thing to someone looking at the screen
      // whichever code path produced it (see voice_service.py's
      // _HUD_STATE). "ended" means the loop went back to dormant, NOT
      // that a session closed: nothing here is a session any more.
      onLiveState: (data: WSLiveStateMessage["data"]) => {
        if (!active) return;
        if (data.state === "ended") {
          setSpeaking(false);
          setListening(false);
          liveTurnRef.current = null;
          levelsRef.current = new Array(SPEAKING_BAND_COUNT).fill(0);
          return;
        }
        setSpeaking(data.state === "speaking");
        setListening(data.state === "listening");
        if (data.state === "listening") liveTurnRef.current = null;
      },
      onClose: () => {
        if (active) setConnected(false);
      },
    });

    socket
      .connect()
      .then(() => {
        if (active) setConnected(true);
      })
      .catch(() => {
        if (active) setError("Could not connect to the backend.");
      });
    socketRef.current = socket;
    setCorrelationId(socket.correlationId);

    return () => {
      active = false;
      socket.close();
    };
  }, []);

  /** Shared by typed submit AND voice input (Task 2: voice feeds the
   * EXISTING chat path, not a separate voice-only one -- both call this
   * one function, which calls the same ChatSocket.sendChat typing uses).
   */
  function sendUserText(text: string): void {
    if (!text || sending || !connected || !socketRef.current || pendingApprovalRef.current) {
      return;
    }
    setError(null);
    setSending(true);
    setMessages((prev) => [...prev, { id: crypto.randomUUID(), role: "user", text }]);
    try {
      socketRef.current.sendChat(text);
    } catch (err) {
      setSending(false);
      setError(err instanceof Error ? err.message : "Failed to send message.");
    }
  }

  function respondToApproval(approved: boolean): void {
    if (!socketRef.current || !pendingApprovalRef.current) return;
    try {
      socketRef.current.sendApprovalResponse(approved, pendingApprovalRef.current.request_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to send response.");
    }
    setPendingApproval(null);
  }

  return {
    messages,
    sending,
    connected,
    error,
    pendingApproval,
    languagePref,
    setLanguagePref,
    listening,
    correlationId,
    speaking,
    levelsRef,
    sendUserText,
    respondToApproval,
  };
}
