export function parseHash(hash) {
  if (typeof hash !== "string" || !(hash === "#diff" || hash.startsWith("#diff?"))) {
    return { view: "live", a: "", b: "", focus: "" };
  }
  const queryStart = hash.indexOf("?");
  const params = new URLSearchParams(queryStart >= 0 ? hash.slice(queryStart + 1) : "");
  return {
    view: "diff",
    a: params.get("a") ?? "",
    b: params.get("b") ?? "",
    focus: params.get("focus") ?? "",
  };
}

export function buildDiffHash({ a = "", b = "", focus = "" } = {}) {
  const params = new URLSearchParams();
  if (a) {
    params.set("a", a);
  }
  if (b) {
    params.set("b", b);
  }
  if (focus) {
    params.set("focus", focus);
  }
  const query = params.toString();
  return query ? `diff?${query}` : "diff";
}

export function buildShareUrl(location, params) {
  const origin =
    typeof location?.origin === "string" && location.origin !== "null" ? location.origin : "";
  const pathname = location?.pathname || "/";
  const search = location?.search || "";
  return `${origin}${pathname}${search}#${buildDiffHash(params)}`;
}
