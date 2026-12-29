function formatCount(value) {
  if (typeof value !== "number" || Number.isNaN(value)) {
    return "-";
  }
  return value.toLocaleString();
}

const STATUS_LABELS = {
  idle: "No session",
  connecting: "Connecting",
  open: "Live",
  reconnecting: "Reconnecting",
  error: "Error",
};

function Stat({ label, value }) {
  return (
    <div className="stat">
      <span className="stat-label">{label}</span>
      <span className="stat-value">{value}</span>
    </div>
  );
}

export default function StatsBar({ status, frame, heartbeatAt, manifest, error }) {
  const meta = frame?.meta ?? {};
  const statusLabel = STATUS_LABELS[status] ?? status;
  const fallback = meta.fallback === true || manifest?.fallback === true;
  const blockerOn = manifest?.blocker === true;
  return (
    <section className="stats-bar" aria-label="Stream stats">
      <div className="stats-grid">
        <Stat label="Stream" value={statusLabel} />
        <Stat label="Seq" value={frame?.seq ?? "-"} />
        <Stat label="Samples" value={formatCount(meta.samples)} />
        <Stat
          label="Rate"
          value={typeof meta.rate_hz === "number" ? `${formatCount(meta.rate_hz)} Hz` : "-"}
        />
        <Stat label="Errors" value={formatCount(meta.errors)} />
        <Stat label="Captured" value={meta.captured_at ?? manifest?.captured_at ?? "-"} />
        <Stat
          label="Heartbeat"
          value={heartbeatAt ? new Date(heartbeatAt).toLocaleTimeString() : "-"}
        />
      </div>
      <div className="badges">
        {fallback && (
          <span className="badge badge-warn">thread mode (no event loop found)</span>
        )}
        {manifest?.async_aware === true && !fallback && (
          <span className="badge badge-ok">async-aware</span>
        )}
        {blockerOn && (
          <span
            className="badge badge-info"
            title={
              typeof manifest?.blocker_threshold_ms === "number"
                ? `threshold ${manifest.blocker_threshold_ms} ms`
                : undefined
            }
          >
            blocker detection on
          </span>
        )}
        {error && (
          <span className="badge badge-error" role="status">
            {error}
          </span>
        )}
      </div>
    </section>
  );
}
