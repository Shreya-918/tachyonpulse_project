import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "./App.jsx";

class FakeWebSocket {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.sent = [];
    this.closed = false;
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(JSON.parse(data));
  }

  close() {
    this.closed = true;
  }

  emitOpen() {
    this.onopen?.({});
  }

  emitMessage(payload) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  emitError() {
    this.onerror?.({});
  }

  emitClose() {
    this.onclose?.({});
  }
}

const SESSION = {
  id: "s_20261219T100000_4242",
  label: "A",
  pid: 4242,
  captured_at: "2026-12-19T10:00:00Z",
  duration_s: 10.0,
  rate_hz: 500,
  mode: "wall",
  async_aware: true,
  async_mode: "running",
  fallback: false,
  total_samples: 4063,
  folded: "runs/s_20261219T100000_4242/chunks/000001.folded",
  binary: "runs/s_20261219T100000_4242/samples.bin",
  status: "complete",
};

const TREE = {
  name: "root",
  value: 100,
  children: [
    { name: "tid:1", value: 100, children: [{ name: "app.py:block:18", value: 100, children: [] }] },
  ],
};

function jsonResponse(body, { ok = true, status = 200, statusText = "OK" } = {}) {
  return {
    ok,
    status,
    statusText,
    json: async () => body,
  };
}

function stubSessions(rows) {
  const fetchMock = vi.fn().mockResolvedValue(jsonResponse(rows));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

async function renderWithSession(rows = [SESSION]) {
  stubSessions(rows);
  render(<App />);
  await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
  return FakeWebSocket.instances[0];
}

describe("App dashboard", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows an empty state and does not open a socket when there are no sessions", async () => {
    const fetchMock = stubSessions([]);
    render(<App />);

    expect(await screen.findByText("No captures yet")).toBeTruthy();
    expect(screen.getByLabelText("Session picker")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledWith("/api/sessions", { signal: expect.any(AbortSignal) });
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("shows a loading state before the session list resolves", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<App />);
    expect(screen.getByText("Loading sessions...")).toBeTruthy();
  });

  it("surfaces a session-list error with the backend hint", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("connection refused")));
    render(<App />);
    expect(await screen.findByText("Could not load sessions")).toBeTruthy();
    expect(
      screen.getByText("Cannot reach the TachyonPulse backend. Is `pulse serve` running?"),
    ).toBeTruthy();
  });

  it("subscribes to the selected session and renders frame stats and flamegraph", async () => {
    const socket = await renderWithSession();

    expect(screen.getByRole("option", { name: "[A] s_20261219T100000_4242 - complete" })).toBeTruthy();
    expect(socket.url).toMatch(/\/ws\/stream$/);

    act(() => socket.emitOpen());
    expect(socket.sent).toEqual([
      {
        type: "subscribe",
        session: SESSION.id,
        interval_ms: 2000,
        filter: "",
      },
    ]);

    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 7,
        tree: TREE,
        meta: { samples: 4063, rate_hz: 500, errors: 2, captured_at: "2026-12-19T10:00:02Z" },
      }),
    );

    const stats = screen.getByLabelText("Stream stats");
    expect(within(stats).getByText("Live")).toBeTruthy();
    expect(within(stats).getByText("7")).toBeTruthy();
    expect(within(stats).getByText("4,063")).toBeTruthy();
    expect(within(stats).getByText("500 Hz")).toBeTruthy();
    expect(within(stats).getByText("2026-12-19T10:00:02Z")).toBeTruthy();
    expect(within(stats).getByText("async-aware")).toBeTruthy();

    const graph = screen.getByTestId("flamegraph");
    await waitFor(() => expect(graph.querySelector("svg.d3-flame-graph")).toBeTruthy());
    await waitFor(() => expect(graph.textContent).toContain("app.py:block:18"));
  });

  it("updates the stats when later frames and heartbeats arrive", async () => {
    const socket = await renderWithSession();
    act(() => socket.emitOpen());
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: TREE,
        meta: { samples: 10, rate_hz: 500, errors: 0, captured_at: "t1" },
      }),
    );
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 2,
        tree: TREE,
        meta: { samples: 20, rate_hz: 500, errors: 0, captured_at: "t2" },
      }),
    );
    const stats = screen.getByLabelText("Stream stats");
    expect(within(stats).getByText("2")).toBeTruthy();
    expect(within(stats).getByText("20")).toBeTruthy();
    expect(within(stats).getByText("t2")).toBeTruthy();

    act(() => socket.emitMessage({ type: "heartbeat" }));
    const heartbeat = within(stats).getByText("Heartbeat").parentElement;
    expect(heartbeat.textContent).not.toContain("-");
  });

  it("shows the fallback badge when the server reports thread-mode fallback", async () => {
    const socket = await renderWithSession([{ ...SESSION, async_aware: false }]);
    act(() => socket.emitOpen());
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: TREE,
        meta: { samples: 5, rate_hz: 500, errors: 0, captured_at: "t1", fallback: true },
      }),
    );
    expect(screen.getByText("thread mode (no event loop found)")).toBeTruthy();
  });

  it("shows the fallback badge from the session manifest without an async-aware badge", async () => {
    const socket = await renderWithSession([
      { ...SESSION, async_aware: false, async_mode: null, fallback: true },
    ]);
    act(() => socket.emitOpen());
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: TREE,
        meta: { samples: 5, rate_hz: 500, errors: 0, captured_at: "t1" },
      }),
    );
    expect(screen.getByText("thread mode (no event loop found)")).toBeTruthy();
    expect(screen.queryByText("async-aware")).toBeNull();
  });

  it("shows a stream error before the first frame as an error state", async () => {
    const socket = await renderWithSession();
    act(() => socket.emitOpen());
    act(() => socket.emitMessage({ type: "error", message: "target exited" }));

    expect(screen.getByText("Stream error")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("target exited");
  });

  it("keeps the last flamegraph visible when a later stream error arrives", async () => {
    const socket = await renderWithSession();
    act(() => socket.emitOpen());
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: TREE,
        meta: { samples: 100, rate_hz: 500, errors: 0, captured_at: "t1" },
      }),
    );
    act(() => socket.emitMessage({ type: "error", message: "capture failed" }));
    expect(screen.getByTestId("flamegraph")).toBeTruthy();
    expect(screen.getByText("capture failed")).toBeTruthy();
  });

  it("shows an empty-sample state for a connected capture with no stacks yet", async () => {
    const socket = await renderWithSession();
    act(() => socket.emitOpen());
    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: { name: "root", value: 0, children: [] },
        meta: { samples: 0, rate_hz: 500, errors: 0, captured_at: "t1" },
      }),
    );
    expect(screen.getByText("No samples yet")).toBeTruthy();
    expect(screen.queryByTestId("flamegraph")).toBeNull();
  });

  it("refreshes the session list on demand", async () => {
    const fetchMock = stubSessions([SESSION]);
    render(<App />);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    fetchMock.mockResolvedValueOnce(
      jsonResponse([{ ...SESSION, id: "s_20261219T110000_9999", label: "B" }]),
    );
    act(() => screen.getByRole("button", { name: "Refresh" }).click());

    expect(await screen.findByRole("option", { name: "[B] s_20261219T110000_9999 - complete" })).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
