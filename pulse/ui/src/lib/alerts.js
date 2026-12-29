export const ALERT_HISTORY_LIMIT = 200;
export const ALERT_SEVERITIES = ["low", "medium", "high"];

export function severityForBlockedMs(blockedMs) {
  if (typeof blockedMs !== "number" || !Number.isFinite(blockedMs) || blockedMs < 0) {
    return null;
  }
  if (blockedMs < 50) {
    return "low";
  }
  if (blockedMs < 200) {
    return "medium";
  }
  return "high";
}

function isNonEmptyString(value) {
  return typeof value === "string" && value.length > 0;
}

/**
 * Validate one C4 alert and keep only alerts for the subscribed session.
 * Returns null for malformed messages, missing ids, or another session's alert.
 */
export function normalizeAlert(message, sessionId) {
  if (!message || typeof message !== "object") {
    return null;
  }
  if (message.type !== "alert") {
    return null;
  }
  if (!isNonEmptyString(message.id) || !isNonEmptyString(sessionId)) {
    return null;
  }
  if (message.session !== sessionId) {
    return null;
  }
  if (!ALERT_SEVERITIES.includes(message.severity)) {
    return null;
  }
  const evidence = message.evidence;
  if (!evidence || typeof evidence !== "object") {
    return null;
  }
  return {
    type: "alert",
    id: message.id,
    session: message.session,
    kind: isNonEmptyString(message.kind) ? message.kind : "event_loop_block",
    severity: message.severity,
    evidence: { ...evidence },
  };
}

/**
 * Append one alert, deduplicating by id and keeping the newest 200 alerts.
 * Returns the original array when the message is ignored so React can skip a render.
 */
export function appendAlert(alerts, message, sessionId, limit = ALERT_HISTORY_LIMIT) {
  const normalized = normalizeAlert(message, sessionId);
  if (!normalized) {
    return alerts;
  }
  const current = Array.isArray(alerts) ? alerts : [];
  if (current.some((alert) => alert.id === normalized.id)) {
    return current;
  }
  const next = [...current, normalized];
  const cap = Number.isInteger(limit) && limit > 0 ? limit : ALERT_HISTORY_LIMIT;
  return next.length > cap ? next.slice(next.length - cap) : next;
}

export function parseFrameName(name) {
  if (typeof name !== "string" || name.length === 0) {
    return null;
  }
  const lineColon = name.lastIndexOf(":");
  if (lineColon <= 0) {
    return null;
  }
  const lineText = name.slice(lineColon + 1);
  if (!/^\d+$/.test(lineText)) {
    return null;
  }
  const rest = name.slice(0, lineColon);
  const funcColon = rest.lastIndexOf(":");
  if (funcColon <= 0) {
    return null;
  }
  return {
    file: rest.slice(0, funcColon),
    func: rest.slice(funcColon + 1),
    line: Number(lineText),
  };
}

export function normalizeFile(file) {
  if (typeof file !== "string") {
    return "";
  }
  const parts = file.split(/[\\/]/);
  return (parts[parts.length - 1] || "").toLowerCase();
}

/** File + function pairs from the alert's await chain (including co_qualname). */
export function alertChainEntries(alert) {
  const evidence = alert?.evidence;
  if (!evidence || typeof evidence !== "object") {
    return [];
  }
  const names = Array.isArray(evidence.await_chain) ? evidence.await_chain : [];
  const qualnames = Array.isArray(evidence.await_chain_qualnames)
    ? evidence.await_chain_qualnames
    : [];
  const files = Array.isArray(evidence.await_chain_files)
    ? evidence.await_chain_files
    : [];
  const entries = [];
  for (let index = 0; index < names.length; index += 1) {
    const file =
      typeof files[index] === "string"
        ? files[index]
        : index === names.length - 1
          ? evidence.file
          : null;
    const func =
      typeof qualnames[index] === "string" ? qualnames[index] : names[index];
    if (typeof file === "string" && typeof func === "string") {
      entries.push({ file, func });
    }
  }
  if (entries.length === 0) {
    const file = evidence.file;
    const func =
      typeof evidence.co_qualname === "string"
        ? evidence.co_qualname
        : evidence.coro;
    if (typeof file === "string" && typeof func === "string") {
      entries.push({ file, func });
    }
  }
  return entries;
}

/**
 * Match a flamegraph frame (`file:qualname:line`) by file and function along the
 * alert's await chain. Line numbers are intentionally ignored: the sampler and the
 * monitor can observe different lines of the same blocking function.
 */
export function alertMatchesFrame(frameName, alert) {
  const frame = parseFrameName(frameName);
  if (!frame) {
    return false;
  }
  const frameFile = normalizeFile(frame.file);
  return alertChainEntries(alert).some(
    (entry) =>
      normalizeFile(entry.file) === frameFile && entry.func === frame.func,
  );
}

export function formatBlockedMs(value) {
  return typeof value === "number" && Number.isFinite(value)
    ? `${value.toFixed(1)} ms`
    : "-";
}
