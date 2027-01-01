import { useCallback, useEffect, useMemo, useState } from "react";

import { fetchSessions, streamUrl } from "./api/client.js";
import AlertTimeline from "./components/AlertTimeline.jsx";
import AlertToast from "./components/AlertToast.jsx";
import DiffView from "./components/DiffView.jsx";
import FlameGraph from "./components/FlameGraph.jsx";
import Message from "./components/Message.jsx";
import SessionPicker from "./components/SessionPicker.jsx";
import StatsBar from "./components/StatsBar.jsx";
import { useFlamegraphSocket } from "./hooks/useFlamegraphSocket.js";
import {
  asyncOnlyTree,
  containsTaskBand,
  taskIdFromName,
} from "./lib/taskTree.js";
import { buildDiffHash, parseHash } from "./lib/urlState.js";

function isRenderableTree(tree) {
  if (!tree || typeof tree !== "object") {
    return false;
  }
  const value = typeof tree.value === "number" ? tree.value : 0;
  const children = Array.isArray(tree.children) ? tree.children : [];
  return value > 0 || children.length > 0;
}

function SelectionDetails({ selection }) {
  const path =
    Array.isArray(selection.path) && selection.path.length > 0
      ? selection.path
      : [{ name: selection.name, value: selection.value }];
  const stack = path.filter((node) => node.name !== "root");
  let taskBand = null;
  for (const node of stack) {
    if (taskIdFromName(node.name) !== null) {
      taskBand = node;
    }
  }
  const taskId = taskBand ? taskIdFromName(taskBand.name) : null;

  return (
    <div className="selection" role="status" aria-label="Selected frame">
      <p>
        Selected: <code>{selection.name}</code> -{" "}
        {selection.value.toLocaleString()} samples
      </p>
      {taskBand && (
        <p>
          Task: <code>{taskBand.name}</code> (task id <code>{taskId}</code>)
        </p>
      )}
      {stack.length > 0 && (
        <p>
          {taskBand ? "Await chain" : "Stack path"}:{" "}
          <code>{stack.map((node) => node.name).join(" → ")}</code>
        </p>
      )}
    </div>
  );
}

export default function App() {
  const initialHash = useMemo(
    () => parseHash(typeof window !== "undefined" ? window.location.hash : ""),
    [],
  );
  const [view, setView] = useState(initialHash.view);
  const [diffParams, setDiffParams] = useState({
    a: initialHash.a,
    b: initialHash.b,
    focus: initialHash.focus,
  });
  const [sessions, setSessions] = useState([]);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionsError, setSessionsError] = useState(null);
  const [selectedId, setSelectedId] = useState(null);
  const [selectedNode, setSelectedNode] = useState(null);
  const [asyncOnly, setAsyncOnly] = useState(false);
  const [selectedAlertId, setSelectedAlertId] = useState(null);
  const [dismissedAlertId, setDismissedAlertId] = useState(null);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    if (view === "diff") {
      const hash = `#${buildDiffHash(diffParams)}`;
      if (window.location.hash !== hash) {
        const base = `${window.location.pathname}${window.location.search}`;
        window.history.replaceState(null, "", `${base}${hash}`);
      }
    } else if (window.location.hash) {
      const base = `${window.location.pathname}${window.location.search}`;
      window.history.replaceState(null, "", base || "/");
    }
  }, [view, diffParams]);

  useEffect(() => {
    if (typeof window === "undefined") {
      return undefined;
    }
    const handleHashChange = () => {
      const next = parseHash(window.location.hash);
      setView(next.view);
      if (next.view === "diff") {
        setDiffParams({ a: next.a, b: next.b, focus: next.focus });
      }
    };
    window.addEventListener("hashchange", handleHashChange);
    return () => window.removeEventListener("hashchange", handleHashChange);
  }, []);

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
    if (view !== "live") {
      return undefined;
    }
    const controller = new AbortController();
    loadSessions(controller.signal);
    return () => controller.abort();
  }, [loadSessions, view]);

  useEffect(() => {
    setSelectedNode(null);
    setAsyncOnly(false);
    setSelectedAlertId(null);
    setDismissedAlertId(null);
  }, [selectedId]);

  const manifest = useMemo(
    () => sessions.find((session) => session.id === selectedId) ?? null,
    [sessions, selectedId],
  );

  const stream = useFlamegraphSocket(streamUrl(), {
    sessionId: view === "live" ? selectedId : null,
    intervalMs: 2000,
  });

  const handleRefresh = useCallback(() => {
    loadSessions();
  }, [loadSessions]);

  const handleDiffParamsChange = useCallback((patch) => {
    setDiffParams((current) => ({ ...current, ...patch }));
  }, []);

  const handleSelectNode = useCallback((node) => {
    setSelectedNode(node);
  }, []);

  const handleAsyncOnlyChange = useCallback((event) => {
    setAsyncOnly(event.target.checked);
    setSelectedNode(null);
  }, []);

  const alerts = stream.alerts ?? [];
  const selectedAlert = useMemo(
    () => alerts.find((alert) => alert.id === selectedAlertId) ?? null,
    [alerts, selectedAlertId],
  );
  const latestAlert = alerts.length > 0 ? alerts[alerts.length - 1] : null;
  const toastAlert =
    latestAlert && latestAlert.id !== dismissedAlertId ? latestAlert : null;

  const handleSelectAlert = useCallback((alert) => {
    if (alert?.id) {
      setSelectedAlertId(alert.id);
    }
  }, []);

  const handleDismissAlert = useCallback((alert) => {
    if (alert?.id) {
      setDismissedAlertId(alert.id);
    }
  }, []);

  const streamTree = stream.frame?.tree ?? null;
  const hasTasks = useMemo(() => containsTaskBand(streamTree), [streamTree]);
  const displayTree = useMemo(() => {
    if (!streamTree) {
      return null;
    }
    if (asyncOnly && hasTasks) {
      return asyncOnlyTree(streamTree);
    }
    return streamTree;
  }, [streamTree, asyncOnly, hasTasks]);

  return (
    <div className="app">
      <header className="app-header">
        <div>
          <h1>TachyonPulse</h1>
          <p className="tagline">Live Python profiler dashboard</p>
        </div>
        <nav className="view-tabs" aria-label="Dashboard views">
          <button
            type="button"
            className={view === "live" ? "view-tab-active" : ""}
            aria-pressed={view === "live"}
            onClick={() => setView("live")}
          >
            Live
          </button>
          <button
            type="button"
            className={view === "diff" ? "view-tab-active" : ""}
            aria-pressed={view === "diff"}
            onClick={() => setView("diff")}
          >
            Diff
          </button>
        </nav>
      </header>

      <main className="layout">
        {view === "diff" ? (
          <DiffView
            baselineId={diffParams.a}
            currentId={diffParams.b}
            focus={diffParams.focus}
            onChange={handleDiffParamsChange}
          />
        ) : (
          <>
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

            <AlertToast
              alert={toastAlert}
              onSelect={handleSelectAlert}
              onDismiss={handleDismissAlert}
            />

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
                  <div className="graph-toolbar">
                    <label className="toggle">
                      <input
                        type="checkbox"
                        checked={asyncOnly && hasTasks}
                        onChange={handleAsyncOnlyChange}
                        disabled={!hasTasks}
                      />
                      Async only
                    </label>
                    <span className="graph-hint">
                      {hasTasks
                        ? "Task bands are grouped under their OS thread"
                        : "No asyncio task bands in this capture"}
                    </span>
                  </div>
                  <FlameGraph
                    tree={displayTree}
                    onSelect={handleSelectNode}
                    highlightAlert={selectedAlert}
                  />
                  {selectedNode && <SelectionDetails selection={selectedNode} />}
                </>
              )}
            </section>

            {selectedId && (
              <AlertTimeline
                alerts={alerts}
                selectedAlertId={selectedAlertId}
                onSelect={handleSelectAlert}
              />
            )}
          </>
        )}
      </main>
    </div>
  );
}
