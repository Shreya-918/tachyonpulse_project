/**
 * Task-band view helpers for normalized C3 trees (T2.2).
 *
 * The backend normalizes raw `<task>:Task-N:0` markers into `[task N]` bands before
 * streaming C4 frames. The dashboard only needs to recognise those bands, extract the
 * task id for the selection panel, and build the optional "Async only" view.
 */

const TASK_BAND_RE = /^\[task\s+([^\]]+)\]$/;
const TASK_PARENT_SUFFIX_RE = /\s*\(\d+\s+parents?\)$/;

export function isTaskBandName(name) {
  if (typeof name !== "string") {
    return false;
  }
  return (
    name === "[task]" ||
    TASK_BAND_RE.test(name) ||
    name.startsWith("<task>:")
  );
}

export function taskIdFromName(name) {
  if (typeof name !== "string") {
    return null;
  }
  let label = null;
  const bandMatch = TASK_BAND_RE.exec(name);
  if (bandMatch) {
    label = bandMatch[1];
  } else if (name.startsWith("<task>:")) {
    let rest = name.slice("<task>:".length);
    const lastColon = rest.lastIndexOf(":");
    if (lastColon >= 0 && /^\d+$/.test(rest.slice(lastColon + 1))) {
      rest = rest.slice(0, lastColon);
    }
    const taskMatch = /^Task-(\d+)(?:\s*\((\d+)\s+parents?\))?$/.exec(rest);
    label = taskMatch ? taskMatch[1] : rest;
  }
  if (label === null) {
    return null;
  }
  const cleaned = label.replace(TASK_PARENT_SUFFIX_RE, "").trim();
  return cleaned || null;
}

export function containsTaskBand(tree) {
  if (!tree || typeof tree !== "object") {
    return false;
  }
  if (isTaskBandName(tree.name)) {
    return true;
  }
  return Array.isArray(tree.children) && tree.children.some(containsTaskBand);
}

function sortChildren(children) {
  children.sort((a, b) => b.value - a.value || a.name.localeCompare(b.name));
  return children;
}

function pruneAsync(node, insideTask) {
  const children = Array.isArray(node.children) ? node.children : [];
  if (insideTask || isTaskBandName(node.name)) {
    return {
      ...node,
      children: children.map((child) => pruneAsync(child, true)),
    };
  }

  const kept = [];
  for (const child of children) {
    if (!containsTaskBand(child)) {
      continue;
    }
    const pruned = pruneAsync(child, false);
    if (pruned !== null) {
      kept.push(pruned);
    }
  }
  if (node.name !== "root" && kept.length === 0) {
    return null;
  }
  return {
    ...node,
    value: kept.reduce((sum, child) => sum + child.value, 0),
    children: sortChildren(kept),
  };
}

/**
 * Keep only task-band branches and their OS-thread ancestors.
 *
 * Everything below a task band is preserved (including nested task bands in an
 * await chain). Ancestors on the path from `root` recompute `value` from kept
 * children, so the async-only root total is the async sample count.
 */
export function asyncOnlyTree(tree) {
  if (!tree || typeof tree !== "object") {
    return tree;
  }
  return pruneAsync(tree, false);
}
