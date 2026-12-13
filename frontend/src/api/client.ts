// Thin typed wrapper around fetch for the REST API. Keeps transport
// concerns (URL, headers, envelope unwrapping) out of React components
// — components call postChat() and get back plain data.

import { generateCorrelationId } from "./correlationId";
import type { ApiResponse, ChatRequest, ChatResponse } from "./types";

// Phase 1: the backend always runs locally on this fixed port (see
// backend/main.py). Becomes configurable once deployment targets exist
// beyond local dev (later phase).
const BACKEND_URL = "http://127.0.0.1:8000";

export interface ChatResult {
  data: ChatResponse;
  correlationId: string;
}

export async function postChat(message: string): Promise<ChatResult> {
  const correlationId = generateCorrelationId();
  const body: ChatRequest = { message };

  const response = await fetch(`${BACKEND_URL}/api/v1/chat`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Correlation-ID": correlationId,
    },
    body: JSON.stringify(body),
  });

  if (!response.ok) {
    throw new Error(`Chat request failed: ${response.status} ${response.statusText}`);
  }

  const envelope = (await response.json()) as ApiResponse<ChatResponse>;
  return { data: envelope.data, correlationId };
}
