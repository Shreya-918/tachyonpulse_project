import { useEffect, useState } from "react";

import { appendAlert } from "../lib/alerts.js";

const INITIAL_RETRY_MS = 1000;
const MAX_RETRY_MS = 10_000;

function initialState(sessionId) {
  return {
    status: sessionId ? "connecting" : "idle",
    frame: null,
    error: null,
    heartbeatAt: null,
    alerts: [],
  };
}

/**
 * Subscribe to one session over the C4 WebSocket and expose the latest frame.
 *
 * The hook owns the socket lifecycle: subscribe on open, parse frame/error/heartbeat
 * messages, reconnect with capped exponential backoff, and close cleanly on unmount or
 * whenever the subscription changes.
 */
export function useFlamegraphSocket(
  url,
  { sessionId = null, intervalMs = 2000, filter = "" } = {},
) {
  const [state, setState] = useState(() => initialState(sessionId));

  useEffect(() => {
    if (!sessionId) {
      setState(initialState(null));
      return undefined;
    }

    let disposed = false;
    let socket = null;
    let retryTimer = null;
    let retryMs = INITIAL_RETRY_MS;

    setState(initialState(sessionId));

    const scheduleReconnect = () => {
      if (disposed) {
        return;
      }
      const delay = retryMs;
      retryMs = Math.min(retryMs * 2, MAX_RETRY_MS);
      retryTimer = window.setTimeout(connect, delay);
    };

    const connect = () => {
      if (disposed) {
        return;
      }
      let ws;
      try {
        ws = new WebSocket(url);
      } catch (error) {
        setState((previous) => ({
          ...previous,
          status: "error",
          error: error instanceof Error ? error.message : "cannot open WebSocket",
        }));
        scheduleReconnect();
        return;
      }
      socket = ws;

      ws.onopen = () => {
        if (disposed) {
          return;
        }
        retryMs = INITIAL_RETRY_MS;
        setState((previous) => ({ ...previous, status: "open", error: null }));
        ws.send(
          JSON.stringify({
            type: "subscribe",
            session: sessionId,
            interval_ms: intervalMs,
            filter,
          }),
        );
      };

      ws.onmessage = (event) => {
        if (disposed) {
          return;
        }
        let message;
        try {
          message = JSON.parse(event.data);
        } catch {
          return;
        }
        if (!message || typeof message !== "object") {
          return;
        }
        if (message.type === "frame") {
          setState((previous) => ({
            ...previous,
            status: "open",
            error: null,
            frame: {
              seq: message.seq,
              tree: message.tree,
              meta: message.meta ?? {},
            },
          }));
        } else if (message.type === "alert") {
          setState((previous) => {
            const alerts = appendAlert(previous.alerts, message, sessionId);
            if (alerts === previous.alerts) {
              return previous;
            }
            return { ...previous, alerts };
          });
        } else if (message.type === "error") {
          setState((previous) => ({
            ...previous,
            error: message.message || "stream error",
          }));
        } else if (message.type === "heartbeat") {
          setState((previous) => ({ ...previous, heartbeatAt: Date.now() }));
        }
      };

      ws.onerror = () => {
        if (disposed) {
          return;
        }
        setState((previous) => ({
          ...previous,
          status: "error",
          error: "stream connection failed",
        }));
      };

      ws.onclose = () => {
        if (disposed) {
          return;
        }
        setState((previous) => ({ ...previous, status: "reconnecting" }));
        scheduleReconnect();
      };
    };

    connect();

    return () => {
      disposed = true;
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
      }
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        try {
          socket.close();
        } catch {
          // Closing an already-closed or failed socket is harmless.
        }
      }
    };
  }, [url, sessionId, intervalMs, filter]);

  return state;
}
