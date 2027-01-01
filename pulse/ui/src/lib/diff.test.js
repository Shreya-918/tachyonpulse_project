import { describe, expect, it } from "vitest";

import {
  DIFF_COLORS,
  countCurrentFrameMatches,
  countFrameMatches,
  diffColorForNode,
  diffFrameKey,
  diffTooltipText,
  formatDeltaPp,
  formatNoiseFloor,
  formatSharePct,
  partitionDiffRows,
} from "./diff.js";

function row(overrides) {
  return {
    file: "C:\\work\\app.py",
    function: "hot",
    line: 12,
    baseline_line: 12,
    current_line: 12,
    baseline_samples: 10,
    current_samples: 40,
    baseline_share: 0.1,
    current_share: 0.4,
    delta_share: 0.3,
    significant: true,
    kind: "regression",
    presence: "present",
    ...overrides,
  };
}

describe("diff helpers", () => {
  it("formats shares, deltas and the backend noise floor", () => {
    expect(formatSharePct(0.1234)).toBe("12.3%");
    expect(formatSharePct(null)).toBe("-");
    expect(formatDeltaPp(0.3)).toBe("+30.0 pp");
    expect(formatDeltaPp(-0.31)).toBe("-31.0 pp");
    expect(formatDeltaPp(0)).toBe("0.0 pp");
    expect(formatNoiseFloor(0.03339601475923533)).toBe("\u00b13.34 pp");
  });

  it("uses only backend kind for colour, never inclusive delta", () => {
    expect(diffColorForNode({ kind: "regression", delta_share: 0.9 })).toBe(
      DIFF_COLORS.regression,
    );
    expect(diffColorForNode({ kind: "improvement", delta_share: 0.9 })).toBe(
      DIFF_COLORS.improvement,
    );
    // Large inclusive delta_share with a neutral backend self classification stays grey.
    expect(
      diffColorForNode({
        kind: "unchanged",
        delta_share: 0.7,
        self_delta_share: 0.005,
      }),
    ).toBe(DIFF_COLORS.unchanged);
  });

  it("sorts regressions and improvements by self-share delta and keeps neutral rows", () => {
    const groups = partitionDiffRows({
      functions: [
        row({ function: "warm", delta_share: 0.12 }),
        row({ function: "hot", delta_share: 0.3 }),
        row({ function: "cold", delta_share: -0.31, kind: "improvement" }),
        row({
          function: "gone",
          delta_share: -0.1,
          kind: "improvement",
          presence: "removed",
          current_share: 0,
          current_samples: 0,
        }),
        row({
          function: "tiny_removed",
          delta_share: -0.02,
          kind: "unchanged",
          presence: "removed",
          current_share: 0,
          current_samples: 0,
        }),
      ],
    });
    expect(groups.regressions.map((item) => item.function)).toEqual(["hot", "warm"]);
    expect(groups.improvements.map((item) => item.function)).toEqual(["cold", "gone"]);
    expect(groups.unchanged.map((item) => item.function)).toEqual(["tiny_removed"]);
  });

  it("labels inclusive width separately from self-share delta in tooltips", () => {
    const text = diffTooltipText(
      {
        data: {
          name: "C:\\work\\app.py:stable",
          value: 19,
          current: 0.19,
          self_baseline: 0.18,
          self_current: 0.19,
          self_delta_share: 0.01,
          delta_share: 0.7,
          kind: "unchanged",
          line: 7,
        },
      },
      0.03339601475923533,
    );
    expect(text).toContain("Width (inclusive, current): 19 samples (19.0% inclusive share)");
    expect(text).toContain("Self share: 18.0% -> 19.0% (+1.0 pp, unchanged)");
    expect(text).toContain("Noise floor: \u00b13.34 pp");
    expect(text).toContain("line: 7");
  });

  it("counts duplicate call paths and excludes zero-width removed nodes from current matches", () => {
    const tree = {
      name: "root",
      value: 100,
      children: [
        {
          name: "driver.py:run_a",
          value: 60,
          children: [{ name: "app.py:hot", value: 40, children: [] }],
        },
        {
          name: "driver.py:run_b",
          value: 40,
          children: [
            { name: "app.py:hot", value: 15, children: [] },
            { name: "app.py:gone", value: 0, children: [] },
          ],
        },
      ],
    };
    expect(countFrameMatches(tree, "app.py:hot")).toBe(2);
    expect(countCurrentFrameMatches(tree, "app.py:hot")).toBe(2);
    expect(countFrameMatches(tree, "app.py:gone")).toBe(1);
    expect(countCurrentFrameMatches(tree, "app.py:gone")).toBe(0);
    expect(diffFrameKey({ file: "C:\\work\\app.py", function: "hot" })).toBe(
      "C:\\work\\app.py:hot",
    );
  });
});
