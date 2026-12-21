import { useCallback, useEffect, useMemo, useState } from "react";

import { fetchSessions, streamUrl } from "./api/client.js";
import FlameGraph from "./components/FlameGraph.jsx";
import SessionPicker from "./components/SessionPicker.jsx";
import StatsBar from "./components/StatsBar.jsx";
import { useFlamegraphSocket } from "./hooks/useFlamegraphSocket.js";

function isRenderableTree(tree) {
  if (!tree || typeof tree !== "object") {
    return false;
  }
  const value = typeof tree.value === "number" ? tree.value : 0;
  const children = Array.isArray(tree.children) ? tree.children : [];
  return value > 0 || children.length > 0;
}

function Message({ title, detail, tone = "neutral" }) {
  return (
    <div className={`message message-${tone}`} role={tone === "error" ? "alert" : "status"}>
      <strong>{title}</strong>
      {detail && <p>{detail}</p>}
    </div>
  );
}

export default function App() {
  const [sessions, setSessions] = useState([]);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionsError, setSessionsError] = useState(null);
  const [selectedId, setSelectedId] = useState(null);
  const [selectedNode, setSelectedNode] = useState(null);

  const loadSessions = useCallback(async (signal) => {
    setSessionsLoading(true);
    setSessionsError(null);
    try {
      const rows = await fetchSessions(signal);
      setSessions(rows);
      setSelectedId((current) => {
        if (current && rows.some((row) => row.id === current)) {
          return current;
        }
        return rows[0]?.id ?? null;
      });
    } catch (error) {
      if (error?.name === "AbortError") {
        return;
      }
      setSessionsError(error instanceof Error ? error.message : String(error));
    } finally {
      if (!signal?.aborted) {
        setSessionsLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    loadSessions(controller.signal);
    return () => controller.abort();
  }, [loadSessions]);

  useEffect(() => {
    setSelectedNode(null);
  }, [selectedId]);

  const manifest = useMemo(
    () => sessions.find((session) => session.id === selectedId) ?? null,
    [sessions, selectedId],
  );

  const stream = useFlamegraphSocket(streamUrl(), {
    sessionId: selectedId,
    intervalMs: 2000,
  });

  const handleRefresh = useCallback(() => {
    loadSessions();
  }, [loadSessions]);

  const handleSelectNode = useCallback((node) => {
    setSelectedNode(node);
  }, []);

  return (
    <div className="app">
      <header className="app-header">
        <div>
          <h1>TachyonPulse</h1>
          <p className="tagline">Live Python profiler dashboard</p>
        </div>
      </header>

      <main className="layout">
        {sessionsError && (
          <Message
            tone="error"
            title="Could not load sessions"
            detail={sessionsError}
          />
        )}

        <SessionPicker
          sessions={sessions}
          selectedId={selectedId}
          manifest={manifest}
          loading={sessionsLoading}
          onSelect={setSelectedId}
          onRefresh={handleRefresh}
        />

        {selectedId && (
          <StatsBar
            status={stream.status}
            frame={stream.frame}
            heartbeatAt={stream.heartbeatAt}
            manifest={manifest}
            error={stream.error}
          />
        )}

        <section className="panel graph-panel" aria-label="Profile">
          {sessionsLoading && sessions.length === 0 ? (
            <Message title="Loading sessions..." />
          ) : !selectedId ? (
            <Message
              title="No captures yet"
              detail="Run `pulse attach` or `pulse stream`, then press Refresh."
            />
          ) : !stream.frame ? (
            stream.error ? (
              <Message tone="error" title="Stream error" detail={stream.error} />
            ) : (
              <Message title="Waiting for the first frame..." />
            )
          ) : !isRenderableTree(stream.frame.tree) ? (
            <Message
              title="No samples yet"
              detail="The capture is connected but has not recorded any stacks yet."
            />
          ) : (
            <>
              <FlameGraph tree={stream.frame.tree} onSelect={handleSelectNode} />
              {selectedNode && (
                <p className="selection">
                  Selected: <code>{selectedNode.name}</code> -{" "}
                  {selectedNode.value.toLocaleString()} samples
                </p>
              )}
            </>
          )}
        </section>
      </main>
    </div>
  );
}
