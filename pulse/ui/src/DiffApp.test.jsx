import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "./App.jsx";

// jsdom has no SVG transform list; d3-interpolate reads it when d3-flame-graph
// transitions a frame's `transform` attribute on a tree update.
if (typeof SVGElement !== "undefined" && !SVGElement.prototype.transform) {
  Object.defineProperty(SVGElement.prototype, "transform", {
    configurable: true,
    value: { baseVal: { consolidate: () => null } },
  });
}

const NOISE_FLOOR = 0.03339601475923533;
const A_ID = "s_20270101T090000_1";
const B_ID = "s_20270101T100000_2";
const C_ID = "s_20270101T110000_3";

const HOT_KEY = "C:\\work\\app.py:hot";
const WARM_KEY = "C:\\work\\app.py:warm";
const COLD_KEY = "C:\\work\\app.py:cold";
const GONE_KEY = "C:\\work\\app.py:gone";
const STABLE_KEY = "C:\\lib\\profile.py:stable";
const TINY_REMOVED_KEY = "C:\\work\\app.py:tiny_removed";

const SNAPSHOTS = [
  {
    id: C_ID,
    label: null,
    captured_at: "2027-01-01T11:00:00Z",
    mode: "wall",
    rate_hz: 500,
    total_samples: 100,
  },
  {
    id: B_ID,
    label: "B",
    captured_at: "2027-01-01T10:00:00Z",
    mode: "wall",
    rate_hz: 500,
    total_samples: 100,
  },
  {
    id: A_ID,
    label: "A",
    captured_at: "2027-01-01T09:00:00Z",
    mode: "wall",
    rate_hz: 500,
    total_samples: 100,
  },
];

function capture(id, label, selfSamples = 100) {
  return {
    id,
    label,
    mode: "wall",
    rate_hz: 500,
    duration_s: 3.0,
    python_version: "3.15.2",
    load: "fast",
    git_sha: "abc1234",
    async_aware: false,
    async_mode: null,
    fallback: false,
    blocker: false,
    blocker_threshold_ms: null,
    total_samples: selfSamples,
    self_samples: selfSamples,
  };
}

function makeRow(overrides) {
  const {
    file = "C:\\work\\app.py",
    function: fn,
    line = 12,
    baseline_line = line,
    current_line = line,
    baseline_samples = 10,
    current_samples = 40,
    baseline_share = 0.1,
    current_share = 0.4,
    delta_share = 0.3,
    significant = true,
    kind = "regression",
    presence = "present",
  } = overrides;
  return {
    file,
    function: fn,
    line,
    baseline_line,
    current_line,
    baseline_samples,
    current_samples,
    baseline_share,
    current_share,
    delta_share,
    significant,
    kind,
    presence,
  };
}

function treeNode(
  name,
  {
    value = 0,
    baseline = 0,
    current = 0,
    deltaShare = 0,
    selfBaseline = 0,
    selfCurrent = 0,
    selfDelta = 0,
    kind = "unchanged",
    line = null,
    children = [],
  } = {},
) {
  const node = {
    name,
    value,
    baseline,
    current,
    delta: 0,
    delta_share: deltaShare,
    self_baseline: selfBaseline,
    self_current: selfCurrent,
    self_delta_share: selfDelta,
    kind,
    children,
  };
  if (line !== null) {
    node.line = line;
  }
  return node;
}

const HOT_ROW = makeRow({
  function: "hot",
  baseline_share: 0.1,
  current_share: 0.4,
  delta_share: 0.3,
  baseline_samples: 10,
  current_samples: 40,
});
const WARM_ROW = makeRow({
  function: "warm",
  baseline_share: 0.2,
  current_share: 0.32,
  delta_share: 0.12,
  baseline_samples: 20,
  current_samples: 32,
  line: 20,
});
const COLD_ROW = makeRow({
  function: "cold",
  baseline_share: 0.4,
  current_share: 0.09,
  delta_share: -0.31,
  baseline_samples: 40,
  current_samples: 9,
  kind: "improvement",
  line: 30,
});
const GONE_ROW = makeRow({
  function: "gone",
  baseline_share: 0.1,
  current_share: 0.0,
  delta_share: -0.1,
  baseline_samples: 10,
  current_samples: 0,
  kind: "improvement",
  presence: "removed",
  line: 50,
  current_line: null,
});
const STABLE_ROW = makeRow({
  file: "C:\\lib\\profile.py",
  function: "stable",
  baseline_share: 0.18,
  current_share: 0.19,
  delta_share: 0.01,
  baseline_samples: 18,
  current_samples: 19,
  significant: false,
  kind: "unchanged",
  line: 7,
});
const TINY_REMOVED_ROW = makeRow({
  function: "tiny_removed",
  baseline_share: 0.02,
  current_share: 0.0,
  delta_share: -0.02,
  baseline_samples: 2,
  current_samples: 0,
  significant: false,
  kind: "unchanged",
  presence: "removed",
  line: 9,
  current_line: null,
});

const DIFF_TREE = treeNode("root", {
  value: 100,
  baseline: 1.0,
  current: 1.0,
  deltaShare: 0,
  selfBaseline: 1.0,
  selfCurrent: 1.0,
  selfDelta: 0,
  kind: "unchanged",
  children: [
    treeNode("driver.py:loop", {
      value: 100,
      baseline: 0.2,
      current: 0.9,
      deltaShare: 0.7,
      selfBaseline: 0.02,
      selfCurrent: 0.025,
      selfDelta: 0.005,
      kind: "unchanged",
      children: [
        treeNode("driver.py:run_a", {
          value: 76,
          baseline: 0.5,
          current: 0.76,
          deltaShare: 0.26,
          kind: "unchanged",
          children: [
            treeNode(HOT_KEY, {
              value: 25,
              baseline: 0.05,
              current: 0.25,
              deltaShare: 0.2,
              selfBaseline: 0.1,
              selfCurrent: 0.4,
              selfDelta: 0.3,
              kind: "regression",
              line: 12,
            }),
            treeNode(WARM_KEY, {
              value: 32,
              baseline: 0.2,
              current: 0.32,
              deltaShare: 0.12,
              selfBaseline: 0.2,
              selfCurrent: 0.32,
              selfDelta: 0.12,
              kind: "regression",
              line: 20,
            }),
            treeNode(STABLE_KEY, {
              value: 19,
              baseline: 0.18,
              current: 0.19,
              deltaShare: 0.01,
              selfBaseline: 0.18,
              selfCurrent: 0.19,
              selfDelta: 0.01,
              kind: "unchanged",
              line: 7,
            }),
          ],
        }),
        treeNode("driver.py:run_b", {
          value: 24,
          baseline: 0.4,
          current: 0.24,
          deltaShare: -0.16,
          kind: "unchanged",
          children: [
            treeNode(HOT_KEY, {
              value: 15,
              baseline: 0.05,
              current: 0.15,
              deltaShare: 0.1,
              selfBaseline: 0.1,
              selfCurrent: 0.4,
              selfDelta: 0.3,
              kind: "regression",
              line: 12,
            }),
            treeNode(COLD_KEY, {
              value: 9,
              baseline: 0.4,
              current: 0.09,
              deltaShare: -0.31,
              selfBaseline: 0.4,
              selfCurrent: 0.09,
              selfDelta: -0.31,
              kind: "improvement",
              line: 30,
            }),
            treeNode(GONE_KEY, {
              value: 0,
              baseline: 0.1,
              current: 0.0,
              deltaShare: -0.1,
              selfBaseline: 0.1,
              selfCurrent: 0.0,
              selfDelta: -0.1,
              kind: "improvement",
              line: 50,
            }),
            treeNode(TINY_REMOVED_KEY, {
              value: 0,
              baseline: 0.02,
              current: 0.0,
              deltaShare: -0.02,
              selfBaseline: 0.02,
              selfCurrent: 0.0,
              selfDelta: -0.02,
              kind: "unchanged",
              line: 9,
            }),
          ],
        }),
      ],
    }),
  ],
});

const DIFF_PAYLOAD = {
  baseline: capture(A_ID, "A"),
  current: capture(B_ID, "B"),
  total_self_samples: { baseline: 100, current: 100 },
  noise_floor: NOISE_FLOOR,
  noise_floor_source: "measured A/A default (ADR-015)",
  // Deliberately unsorted group arrays: the UI sorts presentation only.
  functions: [WARM_ROW, COLD_ROW, STABLE_ROW, HOT_ROW, GONE_ROW, TINY_REMOVED_ROW],
  regressions: [WARM_ROW, HOT_ROW],
  improvements: [GONE_ROW, COLD_ROW],
  unchanged: [STABLE_ROW, TINY_REMOVED_ROW],
  tree: DIFF_TREE,
};

const SELF_ROW = makeRow({
  function: "hot",
  baseline_share: 0.5,
  current_share: 0.5,
  delta_share: 0.0,
  baseline_samples: 50,
  current_samples: 50,
  significant: false,
  kind: "unchanged",
});
const SELF_PAYLOAD = {
  baseline: capture(A_ID, "A"),
  current: capture(A_ID, "A"),
  total_self_samples: { baseline: 100, current: 100 },
  noise_floor: NOISE_FLOOR,
  noise_floor_source: "measured A/A default (ADR-015)",
  functions: [SELF_ROW],
  regressions: [],
  improvements: [],
  unchanged: [SELF_ROW],
  tree: treeNode("root", {
    value: 100,
    baseline: 1.0,
    current: 1.0,
    selfBaseline: 1.0,
    selfCurrent: 1.0,
    kind: "unchanged",
    children: [
      treeNode(HOT_KEY, {
        value: 50,
        baseline: 0.5,
        current: 0.5,
        selfBaseline: 0.5,
        selfCurrent: 0.5,
        selfDelta: 0.0,
        kind: "unchanged",
        line: 12,
      }),
    ],
  }),
};

function simpleDiffPayload({ currentId, functionName }) {
  const file = "C:\\work\\stale.py";
  const key = `${file}:${functionName}`;
  const row = makeRow({
    file,
    function: functionName,
    baseline_share: 0.1,
    current_share: 0.4,
    delta_share: 0.3,
    kind: "regression",
    line: 1,
  });
  return {
    baseline: capture(A_ID, "A"),
    current: capture(currentId, currentId === B_ID ? "B" : null),
    total_self_samples: { baseline: 100, current: 100 },
    noise_floor: NOISE_FLOOR,
    noise_floor_source: "measured A/A default (ADR-015)",
    functions: [row],
    regressions: [row],
    improvements: [],
    unchanged: [],
    tree: treeNode("root", {
      value: 100,
      baseline: 1.0,
      current: 1.0,
      selfBaseline: 1.0,
      selfCurrent: 1.0,
      kind: "unchanged",
      children: [
        treeNode(key, {
          value: 40,
          baseline: 0.1,
          current: 0.4,
          deltaShare: 0.3,
          selfBaseline: 0.1,
          selfCurrent: 0.4,
          selfDelta: 0.3,
          kind: "regression",
          line: 1,
        }),
      ],
    }),
  };
}

function jsonResponse(body, { ok = true, status = 200, statusText = "OK" } = {}) {
  return {
    ok,
    status,
    statusText,
    json: async () => body,
  };
}

function installFetch({
  sessions = [],
  snapshots = SNAPSHOTS,
  diffHandler = null,
} = {}) {
  const fetchMock = vi.fn((url) => {
    const urlString = String(url);
    if (urlString === "/api/sessions") {
      return Promise.resolve(jsonResponse(sessions));
    }
    if (urlString === "/api/snapshots") {
      return Promise.resolve(jsonResponse(snapshots));
    }
    if (urlString.startsWith("/api/diff?")) {
      const params = new URLSearchParams(urlString.slice(urlString.indexOf("?") + 1));
      if (diffHandler) {
        return diffHandler(params);
      }
      return Promise.resolve(jsonResponse(DIFF_PAYLOAD));
    }
    return Promise.reject(new Error(`unexpected fetch ${urlString}`));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function setHash(hash) {
  window.history.replaceState(null, "", hash ? `/${hash}` : "/");
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function frameByName(graph, name) {
  return Array.from(graph.querySelectorAll("g.frame")).filter(
    (frame) => frame.getAttribute("name") === name,
  );
}

function rowByKey(table, key) {
  return Array.from(table.querySelectorAll("tr.diff-row")).find(
    (row) => row.getAttribute("data-function-key") === key,
  );
}

describe("Diff UI", () => {
  beforeEach(() => {
    setHash("");
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    setHash("");
  });

  it("renders selectors, backend noise floor, sorted sections, removed rows and inclusive/self labels", async () => {
    setHash(`#diff?a=${A_ID}&b=${B_ID}`);
    installFetch();
    render(<App />);

    const summary = await screen.findByLabelText("Diff summary");
    expect(summary.textContent).toContain("measured A/A default (ADR-015)");
    expect(summary.textContent).toContain("\u00b13.34 pp");

    expect(screen.getByLabelText("Baseline").value).toBe(A_ID);
    expect(screen.getByLabelText("Target").value).toBe(B_ID);

    const legend = screen.getByLabelText("Diff legend").textContent;
    expect(legend).toContain("Width = current inclusive samples");
    expect(legend).toContain("Colour = backend self-share classification");
    expect(legend).toContain("\u00b13.34 pp");

    const table = screen.getByLabelText("Diff function table");
    const rowsIn = (section) =>
      Array.from(table.querySelectorAll(`tbody[data-section="${section}"] tr.diff-row`));

    const regressionRows = rowsIn("regressions");
    expect(regressionRows.map((row) => row.getAttribute("data-function-key"))).toEqual([
      HOT_KEY,
      WARM_KEY,
    ]);
    expect(regressionRows[0].textContent).toContain("+30.0 pp");
    expect(regressionRows[0].textContent).toContain("10.0%");
    expect(regressionRows[0].textContent).toContain("40.0%");
    expect(regressionRows[1].textContent).toContain("+12.0 pp");

    const improvementRows = rowsIn("improvements");
    expect(improvementRows.map((row) => row.getAttribute("data-function-key"))).toEqual([
      COLD_KEY,
      GONE_KEY,
    ]);
    expect(improvementRows[0].textContent).toContain("-31.0 pp");
    expect(improvementRows[1].getAttribute("data-presence")).toBe("removed");
    expect(improvementRows[1].textContent).toContain("removed");

    const unchangedRows = rowsIn("unchanged");
    expect(unchangedRows.map((row) => row.getAttribute("data-function-key"))).toEqual([
      TINY_REMOVED_KEY,
      STABLE_KEY,
    ]);
    expect(unchangedRows[0].getAttribute("data-presence")).toBe("removed");
    expect(unchangedRows[0].getAttribute("data-kind")).toBe("unchanged");
    expect(unchangedRows[0].textContent).toContain("removed");
    expect(unchangedRows[0].textContent).toContain("-2.0 pp");
    expect(unchangedRows[1].textContent).toContain("+1.0 pp");
  });

  it("colours by backend kind/self-share classification and highlights every matching call path", async () => {
    setHash(`#diff?a=${A_ID}&b=${B_ID}`);
    installFetch();
    render(<App />);

    await screen.findByLabelText("Diff summary");
    const graph = screen.getByTestId("flamegraph");
    await waitFor(() => expect(frameByName(graph, HOT_KEY)).toHaveLength(2));

    // The intermediate node has a large inclusive delta_share (0.70) but a neutral
    // self-share classification from the backend, so it must stay neutral grey.
    const loopFrame = frameByName(graph, "driver.py:loop")[0];
    expect(loopFrame.querySelector("rect").getAttribute("fill")).toBe("#64748b");
    for (const hotFrame of frameByName(graph, HOT_KEY)) {
      expect(hotFrame.querySelector("rect").getAttribute("fill")).toBe("#dc2626");
    }
    expect(frameByName(graph, COLD_KEY)[0].querySelector("rect").getAttribute("fill")).toBe(
      "#2563eb",
    );

    const table = screen.getByLabelText("Diff function table");
    const hotRow = rowByKey(table, HOT_KEY);
    fireEvent.click(hotRow);

    await waitFor(() => {
      const highlighted = Array.from(graph.querySelectorAll("g.frame.frame-highlight"));
      expect(highlighted).toHaveLength(2);
      expect(
        highlighted.every((frame) => frame.getAttribute("name") === HOT_KEY),
      ).toBe(true);
    });
    expect(screen.getByLabelText("Diff selection").textContent).toContain(
      "across 2 matching frames in all call paths",
    );

    await waitFor(() => {
      const params = new URLSearchParams(window.location.hash.split("?")[1]);
      expect(params.get("a")).toBe(A_ID);
      expect(params.get("b")).toBe(B_ID);
      expect(params.get("focus")).toBe(HOT_KEY);
    });

    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Copy diff link" }));
      await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
      const copied = writeText.mock.calls[0][0];
      expect(new URL(copied).hash).toBe(window.location.hash);
      expect(copied.endsWith(window.location.hash)).toBe(true);
      expect(await screen.findByText("Link copied")).toBeTruthy();
    } finally {
      if (descriptor) {
        Object.defineProperty(navigator, "clipboard", descriptor);
      } else {
        delete navigator.clipboard;
      }
    }

    // A removed row (even when within the noise floor / unchanged) is not present in
    // the current capture and must not highlight a zero-width ghost frame.
    const tinyRemovedRow = rowByKey(table, TINY_REMOVED_KEY);
    fireEvent.click(tinyRemovedRow);
    await waitFor(() => {
      const details = screen.getByLabelText("Diff selection").textContent;
      expect(details).toContain("Not present in current capture");
      expect(details).toContain("removed since baseline");
      expect(graph.querySelectorAll("g.frame.frame-highlight")).toHaveLength(0);
    });
  });

  it("restores baseline, target and highlighted function from a pasted hash URL", async () => {
    setHash(
      `#diff?a=${A_ID}&b=${B_ID}&focus=${encodeURIComponent(HOT_KEY)}`,
    );
    installFetch();
    render(<App />);

    await screen.findByLabelText("Diff summary");
    expect(screen.getByLabelText("Baseline").value).toBe(A_ID);
    expect(screen.getByLabelText("Target").value).toBe(B_ID);
    const graph = screen.getByTestId("flamegraph");
    await screen.findByLabelText("Diff selection");
    expect(screen.getByLabelText("Diff selection").textContent).toContain(HOT_KEY);
    await waitFor(() => {
      expect(graph.querySelectorAll("g.frame.frame-highlight")).toHaveLength(2);
    });
    expect(screen.getByLabelText("Share URL").value).toContain(
      `focus=${encodeURIComponent(HOT_KEY)}`,
    );
  });

  it("compares a snapshot with itself as neutral with zero deltas and no regressions", async () => {
    setHash(`#diff?a=${A_ID}&b=${A_ID}`);
    installFetch({
      snapshots: SNAPSHOTS.filter((snapshot) => snapshot.id === A_ID),
      diffHandler: (params) => {
        expect(params.get("a")).toBe(A_ID);
        expect(params.get("b")).toBe(A_ID);
        return Promise.resolve(jsonResponse(SELF_PAYLOAD));
      },
    });
    render(<App />);

    await screen.findByLabelText("Diff summary");
    expect(screen.getByLabelText("Baseline").value).toBe(A_ID);
    expect(screen.getByLabelText("Target").value).toBe(A_ID);

    const table = screen.getByLabelText("Diff function table");
    expect(table.querySelectorAll('tbody[data-section="regressions"] tr.diff-row')).toHaveLength(0);
    expect(table.querySelectorAll('tbody[data-section="improvements"] tr.diff-row')).toHaveLength(0);
    expect(table.textContent).toContain("No regressions above the noise floor.");
    const unchangedRows = table.querySelectorAll(
      'tbody[data-section="unchanged"] tr.diff-row',
    );
    expect(unchangedRows).toHaveLength(1);
    expect(unchangedRows[0].textContent).toContain("0.0 pp");
    expect(unchangedRows[0].getAttribute("data-kind")).toBe("unchanged");

    const graph = screen.getByTestId("flamegraph");
    await waitFor(() => expect(frameByName(graph, HOT_KEY)).toHaveLength(1));
    expect(frameByName(graph, HOT_KEY)[0].querySelector("rect").getAttribute("fill")).toBe(
      "#64748b",
    );
  });

  it("shows a clean 404 error state for a pasted URL with a missing snapshot id", async () => {
    const missingId = "s_20990101T000000_9999";
    setHash(`#diff?a=${missingId}&b=${A_ID}`);
    installFetch({
      diffHandler: () =>
        Promise.resolve(
          jsonResponse(
            { detail: "snapshot not found" },
            { ok: false, status: 404, statusText: "Not Found" },
          ),
        ),
    });
    render(<App />);

    expect(await screen.findByText("Snapshot not found")).toBeTruthy();
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("snapshot not found");
    expect(alert.textContent).toContain(missingId);
    expect(screen.getByLabelText("Baseline").value).toBe(missingId);
    expect(screen.getByLabelText("Baseline").textContent).toContain(
      `${missingId} (not found)`,
    );
    expect(screen.queryByLabelText("Diff function table")).toBeNull();
  });

  it("ignores an older diff request that resolves after a newer selection result", async () => {
    setHash(`#diff?a=${A_ID}&b=${B_ID}`);
    const first = deferred();
    const second = deferred();
    const diffCalls = [];
    installFetch({
      diffHandler: (params) => {
        const request = { a: params.get("a"), b: params.get("b") };
        diffCalls.push(request);
        return request.b === B_ID ? first.promise : second.promise;
      },
    });
    render(<App />);

    await waitFor(() => expect(diffCalls).toHaveLength(1));
    fireEvent.change(screen.getByLabelText("Target"), {
      target: { value: C_ID },
    });
    await waitFor(() => expect(diffCalls).toHaveLength(2));
    expect(diffCalls[1]).toEqual({ a: A_ID, b: C_ID });

    const newer = simpleDiffPayload({ currentId: C_ID, functionName: "newer_func" });
    const older = simpleDiffPayload({ currentId: B_ID, functionName: "older_func" });
    await act(async () => {
      second.resolve(jsonResponse(newer));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(screen.getByLabelText("Diff function table").textContent).toContain(
        "C:\\work\\stale.py:newer_func",
      );
    });
    expect(screen.getByLabelText("Diff function table").textContent).not.toContain(
      "older_func",
    );

    await act(async () => {
      first.resolve(jsonResponse(older));
      await Promise.resolve();
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByLabelText("Diff function table").textContent).toContain(
      "newer_func",
    );
    expect(screen.getByLabelText("Diff function table").textContent).not.toContain(
      "older_func",
    );
  });

  it("switches between the Live and Diff views and keeps the hash shareable", async () => {
    installFetch({ sessions: [], snapshots: SNAPSHOTS });
    render(<App />);

    expect(await screen.findByText("No captures yet")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Diff" }));
    expect(await screen.findByLabelText("Diff summary")).toBeTruthy();
    await waitFor(() => expect(window.location.hash).toBe(`#diff?a=${A_ID}&b=${B_ID}`));

    fireEvent.click(screen.getByRole("button", { name: "Live" }));
    expect(await screen.findByLabelText("Session picker")).toBeTruthy();
    await waitFor(() => expect(window.location.hash).toBe(""));
  });
});
