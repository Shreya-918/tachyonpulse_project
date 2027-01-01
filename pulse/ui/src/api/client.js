const API_BASE = (import.meta.env.VITE_API_BASE || "").replace(/\/$/, "");
const WS_BASE = (import.meta.env.VITE_WS_BASE || "").replace(/\/$/, "");

export function apiUrl(path) {
  return `${API_BASE}${path}`;
}

export function streamUrl(path = "/ws/stream") {
  if (WS_BASE) {
    return `${WS_BASE}${path}`;
  }
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
}

async function requestJson(path, options = {}) {
  let response;
  try {
    response = await fetch(apiUrl(path), options);
  } catch (error) {
    if (error?.name === "AbortError") {
      throw error;
    }
    throw new Error("Cannot reach the TachyonPulse backend. Is `pulse serve` running?");
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body?.detail) {
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
      }
    } catch {
      // Keep the HTTP status text when the body is not JSON.
    }
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

export function fetchSessions(signal) {
  return requestJson("/api/sessions", { signal });
}

export function fetchSession(sessionId, signal) {
  return requestJson(`/api/sessions/${encodeURIComponent(sessionId)}`, { signal });
}

export function fetchSessionTree(sessionId, signal) {
  return requestJson(`/api/sessions/${encodeURIComponent(sessionId)}/tree`, { signal });
}

export function fetchSnapshots(signal) {
  return requestJson("/api/snapshots", { signal });
}

export function fetchDiff(baselineId, currentId, signal) {
  const params = new URLSearchParams({ a: baselineId, b: currentId });
  return requestJson(`/api/diff?${params.toString()}`, { signal });
}
