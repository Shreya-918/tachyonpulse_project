import { describe, expect, it } from "vitest";

import { buildDiffHash, buildShareUrl, parseHash } from "./urlState.js";

describe("diff URL state", () => {
  it("parses live and diff hashes", () => {
    expect(parseHash("")).toEqual({ view: "live", a: "", b: "", focus: "" });
    expect(parseHash("#live")).toEqual({ view: "live", a: "", b: "", focus: "" });
    expect(parseHash("#diff")).toEqual({ view: "diff", a: "", b: "", focus: "" });
    expect(
      parseHash(
        "#diff?a=s_A&b=s_B&focus=C%3A%5Cwork%5Capp.py%3Ahot",
      ),
    ).toEqual({
      view: "diff",
      a: "s_A",
      b: "s_B",
      focus: "C:\\work\\app.py:hot",
    });
  });

  it("round-trips baseline, target and highlighted function through the hash", () => {
    const focus = "C:\\work\\app.py:hot";
    const hash = buildDiffHash({ a: "s_A", b: "s_B", focus });
    expect(hash).toBe("#diff?a=s_A&b=s_B&focus=C%3A%5Cwork%5Capp.py%3Ahot".slice(1));
    expect(parseHash(`#${hash}`)).toEqual({
      view: "diff",
      a: "s_A",
      b: "s_B",
      focus,
    });
    expect(buildDiffHash({})).toBe("diff");
  });

  it("builds a copyable absolute URL from the current location", () => {
    const url = buildShareUrl(
      {
        origin: "http://127.0.0.1:5173",
        pathname: "/",
        search: "?x=1",
      },
      { a: "s_A", b: "s_B", focus: "C:\\work\\app.py:hot" },
    );
    expect(url).toBe(
      "http://127.0.0.1:5173/?x=1#diff?a=s_A&b=s_B&focus=C%3A%5Cwork%5Capp.py%3Ahot",
    );
  });
});
