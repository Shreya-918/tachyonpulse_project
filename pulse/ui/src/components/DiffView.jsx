import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { fetchDiff, fetchSnapshots } from "../api/client.js";
import FlameGraph from "./FlameGraph.jsx";
import Message from "./Message.jsx";
import {
  countCurrentFrameMatches,
  diffColorForNode,
  diffFrameKey,
  diffTooltipText,
  formatDeltaPp,
  formatNoiseFloor,
  formatSharePct,
  partitionDiffRows,
} from "../lib/diff.js";
import { buildShareUrl } from "../lib/urlState.js";

function snapshotLabel(snapshot) {
  const parts = [];
  if (snapshot.label) {
    parts.push(`[${snapshot.label}]`);
  }
  parts.push(snapshot.id);
  if (snapshot.captured_at) {
    parts.push(snapshot.captured_at);
  }
  return parts.join(" - ");
}

function captureText(capture) {
  if (!capture) {
    return "-";
  }
  const label = capture.label ? `[${capture.label}] ` : "";
  return `${label}${capture.id ?? "-"}`;
}

function DiffSelectionDetails({ focus, row, currentMatches, missing }) {
  if (!focus) {
    return (
      <div className="selection diff-selection" role="status" aria-label="Diff selection">
        <p>Select a function row or flamegraph frame to highlight every matching call path.</p>
      </div>
    );
  }
  if (missing) {
    return (
      <div
        className="selection diff-selection diff-selection-missing"
        role="status"
        aria-label="Diff selection"
      >
        <p>
          <code>{focus}</code> - Not present in current capture
          {row?.presence === "removed" ? " (removed since baseline)" : ""}.
        </p>
        {row && (
          <p>
            Baseline self share {formatSharePct(row.baseline_share)} -&gt; current{" "}
            {formatSharePct(row.current_share)} ({formatDeltaPp(row.delta_share)}); current
            width is zero.
          </p>
        )}
      </div>
    );
  }
  return (
    <div className="selection diff-selection" role="status" aria-label="Diff selection">
      <p>
        Highlighted <code>{focus}</code> across {currentMatches} matching frame
        {currentMatches === 1 ? "" : "s"} in all call paths.
      </p>
      {row && (
        <p>
          Self share: {formatSharePct(row.baseline_share)} -&gt;{" "}
          {formatSharePct(row.current_share)} ({formatDeltaPp(row.delta_share)},{" "}
          {row.kind}). Current self samples: {row.current_samples.toLocaleString()}
          {row.line !== null && row.line !== undefined ? `; line ${row.line}` : ""}.
        </p>
      )}
    </div>
  );
}

function DiffTable({ groups, focus, onFocus }) {
  const sections = [
    {
      key: "regressions",
      title: "Regressions",
      hint: "largest self-share increase first",
      rows: groups.regressions,
      empty: "No regressions above the noise floor.",
    },
    {
      key: "improvements",
      title: "Improvements",
      hint: "largest self-share decrease first",
      rows: groups.improvements,
      empty: "No improvements above the noise floor.",
    },
    {
      key: "unchanged",
      title: "Unchanged / within noise floor",
      hint: "backend neutral classification",
      rows: groups.unchanged,
      empty: "No neutral rows.",
    },
  ];

  return (
    <table className="diff-table" aria-label="Diff function table">
      <thead>
        <tr>
          <th scope="col">Function</th>
          <th scope="col">Baseline self</th>
          <th scope="col">Current self</th>
          <th scope="col">Self-share &#916;</th>
          <th scope="col">Presence</th>
        </tr>
      </thead>
      {sections.map((section) => (
        <tbody
          key={section.key}
          className={`diff-group diff-group-${section.key}`}
          data-section={section.key}
        >
          <tr className="diff-group-row">
            <th colSpan={5}>
              {section.title} ({section.rows.length}){" "}
              <span className="diff-group-hint">{section.hint}</span>
            </th>
          </tr>
          {section.rows.length === 0 ? (
            <tr className="diff-empty-row">
              <td colSpan={5}>{section.empty}</td>
            </tr>
          ) : (
            section.rows.map((row) => {
              const key = diffFrameKey(row);
              const selected = focus === key;
              return (
                <tr
                  key={key}
                  className={`diff-row diff-row-${row.kind}${selected ? " diff-row-selected" : ""}`}
                  data-function-key={key}
                  data-kind={row.kind}
                  data-presence={row.presence}
                  aria-selected={selected}
                  tabIndex={0}
                  onClick={() => onFocus(key)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      onFocus(key);
                    }
                  }}
                >
                  <td>
                    <code>{key}</code>
                    {row.line !== null && row.line !== undefined && (
                      <span className="diff-line">line {row.line}</span>
                    )}
                    {row.presence === "removed" && (
                      <span className="badge badge-removed">removed</span>
                    )}
                    {row.presence === "added" && (
                      <span className="badge badge-added">added</span>
                    )}
                  </td>
                  <td className="numeric">{formatSharePct(row.baseline_share)}</td>
                  <td className="numeric">{formatSharePct(row.current_share)}</td>
                  <td className="numeric">{formatDeltaPp(row.delta_share)}</td>
                  <td>{row.presence ?? "present"}</td>
                </tr>
              );
            })
          )}
        </tbody>
      ))}
    </table>
  );
}

export default function DiffView({ baselineId, currentId, focus, onChange }) {
  const [snapshots, setSnapshots] = useState([]);
  const [snapshotsLoading, setSnapshotsLoading] = useState(true);
  const [snapshotsError, setSnapshotsError] = useState(null);
  const [snapshotsReloadKey, setSnapshotsReloadKey] = useState(0);
  const [diff, setDiff] = useState(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState(null);
  const [copyStatus, setCopyStatus] = useState("");
  const diffRequestSeq = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    setSnapshotsLoading(true);
    setSnapshotsError(null);
    fetchSnapshots(controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) {
          return;
        }
        setSnapshots(Array.isArray(rows) ? rows : []);
      })
      .catch((error) => {
        if (controller.signal.aborted || error?.name === "AbortError") {
          return;
        }
        setSnapshotsError(error instanceof Error ? error.message : String(error));
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setSnapshotsLoading(false);
        }
      });
    return () => controller.abort();
  }, [snapshotsReloadKey]);

  useEffect(() => {
    if (snapshotsLoading || snapshotsError || snapshots.length === 0) {
      return;
    }
    let nextA = baselineId;
    let nextB = currentId;
    if (!nextA) {
      const labelledA = snapshots.find((snapshot) => snapshot.label === "A");
      const oldest = snapshots[snapshots.length - 1];
      nextA = (labelledA ?? oldest).id;
    }
    if (!nextB) {
      const labelledB = snapshots.find(
        (snapshot) => snapshot.label === "B" && snapshot.id !== nextA,
      );
      const newestOther = snapshots.find((snapshot) => snapshot.id !== nextA);
      const sameAsBaseline = snapshots.find((snapshot) => snapshot.id === nextA);
      nextB = (labelledB ?? newestOther ?? sameAsBaseline).id;
    }
    if (nextA !== baselineId || nextB !== currentId) {
      onChange({ a: nextA, b: nextB });
    }
  }, [snapshots, snapshotsLoading, snapshotsError, baselineId, currentId, onChange]);

  useEffect(() => {
    const requestId = ++diffRequestSeq.current;
    if (!baselineId || !currentId) {
      setDiff(null);
      setDiffError(null);
      setDiffLoading(false);
      return undefined;
    }
    const controller = new AbortController();
    setDiff(null);
    setDiffError(null);
    setDiffLoading(true);
    fetchDiff(baselineId, currentId, controller.signal)
      .then((result) => {
        if (controller.signal.aborted || diffRequestSeq.current !== requestId) {
          return;
        }
        setDiff(result);
      })
      .catch((error) => {
        if (
          controller.signal.aborted ||
          error?.name === "AbortError" ||
          diffRequestSeq.current !== requestId
        ) {
          return;
        }
        setDiffError({
          message: error instanceof Error ? error.message : String(error),
          status: error?.status ?? null,
        });
      })
      .finally(() => {
        if (!controller.signal.aborted && diffRequestSeq.current === requestId) {
          setDiffLoading(false);
        }
      });
    return () => controller.abort();
  }, [baselineId, currentId]);

  useEffect(() => {
    setCopyStatus("");
  }, [baselineId, currentId, focus]);

  const handleBaselineChange = useCallback(
    (event) => {
      onChange({ a: event.target.value, focus: "" });
    },
    [onChange],
  );

  const handleCurrentChange = useCallback(
    (event) => {
      onChange({ b: event.target.value, focus: "" });
    },
    [onChange],
  );

  const handleFocus = useCallback(
    (key) => {
      onChange({ focus: key });
    },
    [onChange],
  );

  const shareUrl = buildShareUrl(
    typeof window !== "undefined" ? window.location : {},
    { a: baselineId, b: currentId, focus },
  );

  const handleCopy = useCallback(async () => {
    setCopyStatus("");
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error("clipboard unavailable");
      }
      await navigator.clipboard.writeText(shareUrl);
      setCopyStatus("Link copied");
    } catch {
      setCopyStatus("Could not copy link");
    }
  }, [shareUrl]);

  const groups = useMemo(
    () => (diff ? partitionDiffRows(diff) : { regressions: [], improvements: [], unchanged: [] }),
    [diff],
  );

  const allRows = useMemo(
    () => (Array.isArray(diff?.functions) ? diff.functions : []),
    [diff],
  );

  const focusRow = useMemo(
    () => allRows.find((row) => diffFrameKey(row) === focus) ?? null,
    [allRows, focus],
  );

  const currentMatches = useMemo(
    () => (diff && focus ? countCurrentFrameMatches(diff.tree, focus) : 0),
    [diff, focus],
  );

  const focusMissing =
    Boolean(focus) &&
    (focusRow
      ? focusRow.presence === "removed" ||
        focusRow.current_samples === 0 ||
        currentMatches === 0
      : currentMatches === 0);
  const highlightFrame = focus && !focusMissing ? focus : null;

  const baselineKnown = snapshots.some((snapshot) => snapshot.id === baselineId);
  const currentKnown = snapshots.some((snapshot) => snapshot.id === currentId);
  const hasSelection = Boolean(baselineId && currentId);

  const missingIds = [baselineId, currentId].filter(
    (id) => id && !snapshots.some((snapshot) => snapshot.id === id),
  );
  const errorTitle =
    diffError?.status === 404 ? "Snapshot not found" : "Could not load diff";
  const errorDetail = diffError
    ? `${diffError.message}${missingIds.length > 0 ? ` (${missingIds.join(", ")})` : ""}`
    : "";

  return (
    <section className="panel diff-panel" aria-label="Differential profile">
      <div className="diff-toolbar" aria-label="Diff controls">
        <div className="picker-row">
          <label htmlFor="diff-baseline">Baseline</label>
          <select
            id="diff-baseline"
            value={baselineId}
            onChange={handleBaselineChange}
            disabled={snapshotsLoading}
          >
            {!baselineId && <option value="">Select baseline</option>}
            {baselineId && !baselineKnown && (
              <option value={baselineId}>{`${baselineId} (not found)`}</option>
            )}
            {snapshots.map((snapshot) => (
              <option key={snapshot.id} value={snapshot.id}>
                {snapshotLabel(snapshot)}
              </option>
            ))}
          </select>
          <label htmlFor="diff-target">Target</label>
          <select
            id="diff-target"
            value={currentId}
            onChange={handleCurrentChange}
            disabled={snapshotsLoading}
          >
            {!currentId && <option value="">Select target</option>}
            {currentId && !currentKnown && (
              <option value={currentId}>{`${currentId} (not found)`}</option>
            )}
            {snapshots.map((snapshot) => (
              <option key={snapshot.id} value={snapshot.id}>
                {snapshotLabel(snapshot)}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => setSnapshotsReloadKey((value) => value + 1)}
            disabled={snapshotsLoading}
          >
            {snapshotsLoading ? "Loading snapshots..." : "Reload snapshots"}
          </button>
        </div>
        <div className="picker-row diff-share-row">
          <label htmlFor="diff-share-url">Share URL</label>
          <input
            id="diff-share-url"
            className="diff-share-url"
            type="text"
            readOnly
            value={shareUrl}
            onFocus={(event) => event.target.select()}
          />
          <button type="button" onClick={handleCopy}>
            Copy diff link
          </button>
          <span className="diff-copy-status" role="status" aria-live="polite">
            {copyStatus}
          </span>
        </div>
      </div>

      {snapshotsError && (
        <Message tone="error" title="Could not load snapshots" detail={snapshotsError} />
      )}

      {!hasSelection ? (
        snapshotsLoading ? (
          <Message title="Loading snapshots..." />
        ) : snapshots.length === 0 ? (
          <Message
            title="No snapshots yet"
            detail="Run `pulse attach` or `pulse stream` to save snapshots, then reload."
          />
        ) : (
          <Message
            title="Select a baseline and target"
            detail="Choose two snapshots to compute a differential profile."
          />
        )
      ) : diffLoading ? (
        <Message title="Loading diff..." />
      ) : diffError ? (
        <Message tone="error" title={errorTitle} detail={errorDetail} />
      ) : diff ? (
        <>
          <div className="diff-summary" aria-label="Diff summary">
            <p>
              <strong>Baseline:</strong> <code>{captureText(diff.baseline)}</code>{" "}
              <strong>Target:</strong> <code>{captureText(diff.current)}</code>
            </p>
            <p>
              <strong>Noise floor:</strong> {formatNoiseFloor(diff.noise_floor)}{" "}
              <span className="diff-muted">({diff.noise_floor_source})</span>
              {" | "}
              <strong>Self samples:</strong>{" "}
              {Number(diff.baseline?.self_samples ?? 0).toLocaleString()} baseline /{" "}
              {Number(diff.current?.self_samples ?? 0).toLocaleString()} target
            </p>
          </div>
          <div className="diff-legend" aria-label="Diff legend">
            <span className="diff-legend-item">
              <span className="diff-swatch diff-swatch-regression" /> Regression (self share up
              beyond floor)
            </span>
            <span className="diff-legend-item">
              <span className="diff-swatch diff-swatch-improvement" /> Improvement (self share
              down beyond floor)
            </span>
            <span className="diff-legend-item">
              <span className="diff-swatch diff-swatch-unchanged" /> Neutral (within floor)
            </span>
            <span className="diff-legend-note">
              Width = current inclusive samples. Colour = backend self-share classification
              against the {formatNoiseFloor(diff.noise_floor)} noise floor.
            </span>
          </div>

          <FlameGraph
            tree={diff.tree}
            onSelect={(selection) => {
              if (selection?.name && selection.name !== "root") {
                handleFocus(selection.name);
              }
            }}
            colorMapper={diffColorForNode}
            tooltipFormatter={(item) => diffTooltipText(item, diff.noise_floor)}
            highlightFrame={highlightFrame}
          />
          <DiffSelectionDetails
            focus={focus}
            row={focusRow}
            currentMatches={currentMatches}
            missing={focusMissing}
          />
          <DiffTable groups={groups} focus={focus} onFocus={handleFocus} />
        </>
      ) : (
        <Message
          title="Select a baseline and target"
          detail="Choose two snapshots to compute a differential profile."
        />
      )}
    </section>
  );
}
