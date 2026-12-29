import { describe, expect, it } from "vitest";

import {
  ALERT_HISTORY_LIMIT,
  alertChainEntries,
  alertMatchesFrame,
  appendAlert,
  formatBlockedMs,
  normalizeAlert,
  parseFrameName,
  severityForBlockedMs,
} from "./alerts.js";

const SESSION = "s_20261228T100000_4242";

function makeAlert(overrides = {}) {
  return {
    type: "alert",
    id: "blk_1",
    session: SESSION,
    kind: "event_loop_block",
    severity: "medium",
    evidence: {
      file: "app.py",
      line: 18,
      blocked_ms: 51.2,
      coro: "block",
      co_qualname: "Worker.block",
      threshold_ms: 20,
      thread_id: 1,
      task: "Task-8",
      await_chain: ["handle", "block"],
      await_chain_qualnames: ["Worker.handle", "Worker.block"],
      await_chain_files: ["app.py", "app.py"],
      ts: "2026-12-28T10:00:00Z",
    },
    ...overrides,
  };
}

describe("alert helpers", () => {
  it("pins the severity boundaries at 50 and 200 ms", () => {
    expect(severityForBlockedMs(0)).toBe("low");
    expect(severityForBlockedMs(49.9)).toBe("low");
    expect(severityForBlockedMs(50)).toBe("medium");
    expect(severityForBlockedMs(199.9)).toBe("medium");
    expect(severityForBlockedMs(200)).toBe("high");
    expect(severityForBlockedMs(-1)).toBeNull();
    expect(severityForBlockedMs(NaN)).toBeNull();
    expect(severityForBlockedMs("50")).toBeNull();
  });

  it("normalizes valid alerts for the subscribed session only", () => {
    const alert = normalizeAlert(makeAlert(), SESSION);
    expect(alert.id).toBe("blk_1");
    expect(alert.session).toBe(SESSION);
    expect(alert.severity).toBe("medium");
    expect(alert.evidence.file).toBe("app.py");

    expect(normalizeAlert(makeAlert({ session: "s_other" }), SESSION)).toBeNull();
    expect(normalizeAlert(makeAlert({ id: "" }), SESSION)).toBeNull();
    expect(normalizeAlert(makeAlert({ severity: "critical" }), SESSION)).toBeNull();
    expect(normalizeAlert(makeAlert({ evidence: null }), SESSION)).toBeNull();
    expect(normalizeAlert({ type: "frame" }, SESSION)).toBeNull();
    expect(normalizeAlert(null, SESSION)).toBeNull();
    expect(normalizeAlert(makeAlert(), null)).toBeNull();
  });

  it("appends unique alerts by id, capped at 200, without mutating input", () => {
    const initial = [];
    const once = appendAlert(initial, makeAlert(), SESSION);
    expect(once).toHaveLength(1);
    expect(initial).toHaveLength(0);

    const duplicate = appendAlert(once, makeAlert(), SESSION);
    expect(duplicate).toBe(once);

    const wrongSession = appendAlert(once, makeAlert({ id: "blk_other", session: "s_x" }), SESSION);
    expect(wrongSession).toBe(once);

    let alerts = [];
    for (let index = 0; index < 205; index += 1) {
      alerts = appendAlert(alerts, makeAlert({ id: `blk_${index}` }), SESSION);
    }
    expect(ALERT_HISTORY_LIMIT).toBe(200);
    expect(alerts).toHaveLength(200);
    expect(alerts[0].id).toBe("blk_5");
    expect(alerts[199].id).toBe("blk_204");
  });

  it("parses flamegraph frame names and matches by file plus function", () => {
    expect(parseFrameName("app.py:Worker.block:25")).toEqual({
      file: "app.py",
      func: "Worker.block",
      line: 25,
    });
    expect(parseFrameName("tid:1")).toBeNull();
    expect(parseFrameName("")).toBeNull();

    const alert = makeAlert();
    // The alert points at app.py:18 while the sampled frame is at line 25.
    expect(alertMatchesFrame("app.py:Worker.block:25", alert)).toBe(true);
    // Windows-style/full paths still compare by basename.
    expect(alertMatchesFrame("C:\\src\\app.py:Worker.block:25", alert)).toBe(true);
    // Same function name in another file must not match.
    expect(alertMatchesFrame("worker.py:Worker.block:25", alert)).toBe(false);
    // Exact line match is not sufficient without file+function agreement.
    expect(alertMatchesFrame("app.py:other:18", alert)).toBe(false);
    expect(alertMatchesFrame("app.py:block:18", alert)).toBe(false);
    expect(alertMatchesFrame("tid:1", alert)).toBe(false);
  });

  it("builds highlight entries from the await chain, including co_qualname", () => {
    const entries = alertChainEntries(makeAlert());
    expect(entries).toEqual([
      { file: "app.py", func: "Worker.handle" },
      { file: "app.py", func: "Worker.block" },
    ]);

    const minimal = makeAlert({
      evidence: { file: "app.py", co_qualname: "Worker.block", await_chain: ["block"] },
    });
    expect(alertChainEntries(minimal)).toEqual([
      { file: "app.py", func: "block" },
    ]);

    const fallback = makeAlert({
      evidence: { file: "app.py", coro: "block" },
    });
    expect(alertChainEntries(fallback)).toEqual([
      { file: "app.py", func: "block" },
    ]);
    expect(alertChainEntries(null)).toEqual([]);
  });

  it("formats blocked durations safely", () => {
    expect(formatBlockedMs(51.23)).toBe("51.2 ms");
    expect(formatBlockedMs(null)).toBe("-");
    expect(formatBlockedMs(Infinity)).toBe("-");
  });
});
