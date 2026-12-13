// Every client-initiated interaction (a chat POST, a WebSocket
// connection) generates its own correlation ID, matching
// backend/api/middleware.py's expectations — see docs/LOGGING.md §9.

export function generateCorrelationId(): string {
  return crypto.randomUUID();
}
