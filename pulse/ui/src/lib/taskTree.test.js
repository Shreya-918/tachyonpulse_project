import { describe, expect, it } from "vitest";

import {
  asyncOnlyTree,
  containsTaskBand,
  isTaskBandName,
  taskIdFromName,
} from "./taskTree.js";

const MIXED_TREE = {
  name: "root",
  value: 22,
  children: [
    {
      name: "tid:1",
      value: 15,
      children: [
        {
          name: "[task 7]",
          value: 10,
          children: [
            { name: "app.py:block:18", value: 10, children: [] },
          ],
        },
        { name: "app.py:sync:1", value: 5, children: [] },
      ],
    },
    {
      name: "tid:2",
      value: 3,
      children: [
        {
          name: "[task 7]",
          value: 3,
          children: [{ name: "worker.py:other:2", value: 3, children: [] }],
        },
      ],
    },
    {
      name: "tid:3",
      value: 4,
      children: [{ name: "app.py:only_sync:3", value: 4, children: [] }],
    },
  ],
};

describe("taskTree helpers", () => {
  it("recognises raw and normalized task bands", () => {
    expect(isTaskBandName("[task 30]")).toBe(true);
    expect(isTaskBandName("[task 30 (2 parents)]")).toBe(true);
    expect(isTaskBandName("<task>:Task-30:0")).toBe(true);
    expect(isTaskBandName("tid:3636")).toBe(false);
    expect(isTaskBandName("app.py:block:18")).toBe(false);
  });

  it("extracts task ids from normalized and raw names", () => {
    expect(taskIdFromName("[task 30]")).toBe("30");
    expect(taskIdFromName("[task 30 (2 parents)]")).toBe("30");
    expect(taskIdFromName("<task>:Task-30:0")).toBe("30");
    expect(taskIdFromName("<task>:warmup:0")).toBe("warmup");
    expect(taskIdFromName("[task]")).toBeNull();
    expect(taskIdFromName("tid:3636")).toBeNull();
  });

  it("detects whether a tree contains any task band", () => {
    expect(containsTaskBand(MIXED_TREE)).toBe(true);
    expect(
      containsTaskBand({
        name: "root",
        value: 1,
        children: [{ name: "tid:1", value: 1, children: [] }],
      }),
    ).toBe(false);
  });

  it("keeps only task branches and recomputes ancestor totals", () => {
    const snapshot = JSON.parse(JSON.stringify(MIXED_TREE));

    const tree = asyncOnlyTree(MIXED_TREE);

    expect(MIXED_TREE).toEqual(snapshot);
    expect(tree.value).toBe(13);
    expect(tree.children.map((child) => [child.name, child.value])).toEqual([
      ["tid:1", 10],
      ["tid:2", 3],
    ]);
    expect(tree.children[0].children.map((child) => child.name)).toEqual(["[task 7]"]);
    expect(tree.children[1].children[0].value).toBe(3);
  });

  it("keeps nested task bands in an await chain", () => {
    const tree = asyncOnlyTree({
      name: "root",
      value: 10,
      children: [
        { name: "tid:1", value: 10, children: [] },
      ],
    });
    expect(tree).toEqual({ name: "root", value: 0, children: [] });

    const nested = asyncOnlyTree({
      name: "root",
      value: 9,
      children: [
        {
          name: "tid:1",
          value: 9,
          children: [
            {
              name: "[task 1]",
              value: 9,
              children: [
                {
                  name: "outer.py:run:1",
                  value: 9,
                  children: [
                    {
                      name: "[task 2 (2 parents)]",
                      value: 9,
                      children: [
                        { name: "app.py:block:18", value: 9, children: [] },
                      ],
                    },
                  ],
                },
              ],
            },
          ],
        },
      ],
    });
    expect(nested.value).toBe(9);
    expect(nested.children[0].children[0].name).toBe("[task 1]");
    expect(nested.children[0].children[0].children[0].children[0].name).toBe(
      "[task 2 (2 parents)]",
    );
  });
});
