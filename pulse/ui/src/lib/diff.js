export const DIFF_COLORS = {
  regression: "#dc2626",
  improvement: "#2563eb",
  unchanged: "#64748b",
};

export function diffFrameKey(row) {
  return `${row.file}:${row.function}`;
}

/**
 * Colour is driven only by the backend's classification (`kind`), which the diff
 * engine derives from the self-share delta and the backend noise floor. The UI never
 * reclassifies from inclusive node deltas.
 */
export function diffColorForNode(node) {
  return DIFF_COLORS[node?.kind] ?? DIFF_COLORS.unchanged;
}

export function formatSharePct(share) {
  if (typeof share !== "number" || !Number.isFinite(share)) {
    return "-";
  }
  return `${(share * 100).toFixed(1)}%`;
}

export function formatDeltaPp(share) {
  if (typeof share !== "number" || !Number.isFinite(share)) {
    return "-";
  }
  const pp = share * 100;
  if (Math.abs(pp) < 0.05) {
    return "0.0 pp";
  }
  return `${pp > 0 ? "+" : ""}${pp.toFixed(1)} pp`;
}

export function formatNoiseFloor(floor) {
  if (typeof floor !== "number" || !Number.isFinite(floor)) {
    return "-";
  }
  return `\u00b1${(floor * 100).toFixed(2)} pp`;
}

function compareFrameKeys(left, right) {
  return left.file.localeCompare(right.file) || left.function.localeCompare(right.function);
}

/**
 * Group rows by the backend's `kind` field. Sorting is presentation only: regressions
 * put the largest increase in self share first and improvements the largest decrease
 * first. Neutral/removed rows within the noise floor stay available.
 */
export function partitionDiffRows(diff) {
  const functions = Array.isArray(diff?.functions) ? diff.functions : [];
  const pick = (kind, provided) => {
    if (Array.isArray(provided)) {
      return [...provided];
    }
    return functions.filter((row) => row.kind === kind);
  };
  const regressions = pick("regression", diff?.regressions).sort(
    (left, right) =>
      (right.delta_share ?? 0) - (left.delta_share ?? 0) || compareFrameKeys(left, right),
  );
  const improvements = pick("improvement", diff?.improvements).sort(
    (left, right) =>
      (left.delta_share ?? 0) - (right.delta_share ?? 0) || compareFrameKeys(left, right),
  );
  const unchanged = pick("unchanged", diff?.unchanged).sort(
    (left, right) =>
      Math.abs(right.delta_share ?? 0) - Math.abs(left.delta_share ?? 0) ||
      compareFrameKeys(left, right),
  );
  return { regressions, improvements, unchanged };
}

export function countFrameMatches(tree, frameName) {
  if (!tree || !frameName) {
    return 0;
  }
  let count = 0;
  const stack = [tree];
  while (stack.length > 0) {
    const node = stack.pop();
    if (!node || typeof node !== "object") {
      continue;
    }
    if (node.name === frameName) {
      count += 1;
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) {
        stack.push(child);
      }
    }
  }
  return count;
}

/**
 * Count rendered/current frames only: removed diff-tree nodes remain in the tree with
 * a current width of zero, so they must not satisfy a "present in current capture" check.
 */
export function countCurrentFrameMatches(tree, frameName) {
  if (!tree || !frameName) {
    return 0;
  }
  let count = 0;
  const stack = [tree];
  while (stack.length > 0) {
    const node = stack.pop();
    if (!node || typeof node !== "object") {
      continue;
    }
    const value = Number(node.value ?? 0);
    if (node.name === frameName && value > 0) {
      count += 1;
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) {
        stack.push(child);
      }
    }
  }
  return count;
}

export function diffTooltipText(item, noiseFloor = null) {
  const node = item?.data ?? item ?? {};
  const parts = [
    node.name ?? "?",
    `Width (inclusive, current): ${Number(node.value ?? 0).toLocaleString()} samples (${formatSharePct(node.current)} inclusive share)`,
    `Self share: ${formatSharePct(node.self_baseline)} -> ${formatSharePct(node.self_current)} (${formatDeltaPp(node.self_delta_share)}, ${node.kind ?? "unchanged"})`,
  ];
  if (typeof noiseFloor === "number" && Number.isFinite(noiseFloor)) {
    parts.push(`Noise floor: ${formatNoiseFloor(noiseFloor)}`);
  }
  if (node.line !== null && node.line !== undefined) {
    parts.push(`line: ${node.line}`);
  }
  return parts.join(" | ");
}
