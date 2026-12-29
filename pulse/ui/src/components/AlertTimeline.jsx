import { formatBlockedMs } from "../lib/alerts.js";

export default function AlertTimeline({ alerts, selectedAlertId, onSelect }) {
  const rows = [...alerts].reverse();
  return (
    <section className="panel alert-timeline" aria-label="Blocker alerts">
      <div className="alert-timeline-header">
        <h2>Blocker alerts</h2>
        <span className="alert-count" aria-label="Alert count">
          {alerts.length}
        </span>
      </div>
      {rows.length === 0 ? (
        <p className="alert-empty">No blocker alerts yet.</p>
      ) : (
        <ol className="alert-list">
          {rows.map((alert) => {
            const evidence = alert.evidence ?? {};
            const selected = alert.id === selectedAlertId;
            const name = evidence.co_qualname || evidence.coro || "coroutine";
            return (
              <li key={alert.id}>
                <button
                  type="button"
                  className={`alert-item alert-severity-${alert.severity}${
                    selected ? " alert-selected" : ""
                  }`}
                  aria-pressed={selected}
                  data-alert-id={alert.id}
                  onClick={() => onSelect?.(alert)}
                >
                  <span className={`alert-severity-label alert-severity-${alert.severity}`}>
                    {alert.severity}
                  </span>
                  <span className="alert-location">
                    {evidence.file}:{evidence.line}
                  </span>
                  <span className="alert-duration">
                    {formatBlockedMs(evidence.blocked_ms)}
                  </span>
                  <span className="alert-coro">{name}</span>
                  {evidence.task && <span className="alert-task">{evidence.task}</span>}
                  {evidence.ts && <span className="alert-ts">{evidence.ts}</span>}
                </button>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
