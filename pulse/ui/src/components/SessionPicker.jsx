export default function SessionPicker({
  sessions,
  selectedId,
  manifest,
  loading,
  onSelect,
  onRefresh,
}) {
  return (
    <section className="panel session-picker" aria-label="Session picker">
      <div className="picker-row">
        <label htmlFor="session-select">Session</label>
        <select
          id="session-select"
          value={selectedId ?? ""}
          onChange={(event) => onSelect(event.target.value || null)}
          disabled={loading || sessions.length === 0}
        >
          {sessions.length === 0 && <option value="">No sessions</option>}
          {sessions.map((session) => (
            <option key={session.id} value={session.id}>
              {session.label ? `[${session.label}] ` : ""}
              {session.id}
              {session.status ? ` - ${session.status}` : ""}
            </option>
          ))}
        </select>
        <button type="button" onClick={onRefresh} disabled={loading}>
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>
      {manifest && (
        <dl className="session-facts">
          <div>
            <dt>PID</dt>
            <dd>{manifest.pid}</dd>
          </div>
          <div>
            <dt>Mode</dt>
            <dd>{manifest.mode}</dd>
          </div>
          <div>
            <dt>Target rate</dt>
            <dd>{manifest.rate_hz} Hz</dd>
          </div>
          <div>
            <dt>Duration</dt>
            <dd>{manifest.duration_s}s</dd>
          </div>
          <div>
            <dt>Captured</dt>
            <dd>{manifest.captured_at}</dd>
          </div>
          {manifest.label && (
            <div>
              <dt>Label</dt>
              <dd>{manifest.label}</dd>
            </div>
          )}
        </dl>
      )}
    </section>
  );
}
