import { formatBlockedMs } from "../lib/alerts.js";

export default function AlertToast({ alert, onSelect, onDismiss }) {
  if (!alert) {
    return null;
  }
  const evidence = alert.evidence ?? {};
  const location = `${evidence.file ?? "?"}:${evidence.line ?? "?"}`;
  const name = evidence.co_qualname || evidence.coro || "coroutine";
  return (
    <div
      className={`alert-toast alert-severity-${alert.severity}`}
      role="alert"
      aria-label="Blocker alert"
    >
      <button
        type="button"
        className="alert-toast-body"
        onClick={() => onSelect?.(alert)}
      >
        <strong>{String(alert.severity).toUpperCase()} event-loop blocker</strong>
        <span>
          {" "}
          {name} at {location} blocked for {formatBlockedMs(evidence.blocked_ms)}
        </span>
      </button>
      <button
        type="button"
        className="alert-toast-dismiss"
        aria-label="Dismiss alert"
        onClick={() => onDismiss?.(alert)}
      >
        Dismiss
      </button>
    </div>
  );
}
