import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useFlamegraphSocket } from "./useFlamegraphSocket.js";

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

describe("useFlamegraphSocket", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("stays idle without a session", () => {
    const { result } = renderHook(() => useFlamegraphSocket("ws://test/ws/stream"));
    expect(result.current.status).toBe("idle");
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("reconnects with backoff after an unexpected close", () => {
    vi.useFakeTimers();
    const { result, unmount } = renderHook(() =>
      useFlamegraphSocket("ws://test/ws/stream", { sessionId: "s_1" }),
    );
    expect(FakeWebSocket.instances).toHaveLength(1);
    const first = FakeWebSocket.instances[0];

    act(() => first.emitOpen());
    expect(result.current.status).toBe("open");
    act(() => first.emitClose());
    expect(result.current.status).toBe("reconnecting");

    act(() => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.instances).toHaveLength(2);
    const second = FakeWebSocket.instances[1];

    // Consecutive failures back off: the second retry waits 2 s, not 1 s.
    act(() => second.emitClose());
    act(() => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.instances).toHaveLength(2);
    act(() => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.instances).toHaveLength(3);
    const third = FakeWebSocket.instances[2];
    act(() => third.emitOpen());
    expect(result.current.status).toBe("open");

    unmount();
    expect(third.closed).toBe(true);
  });

  it("reports socket errors and ignores malformed messages", () => {
    const { result } = renderHook(() =>
      useFlamegraphSocket("ws://test/ws/stream", { sessionId: "s_1" }),
    );
    const socket = FakeWebSocket.instances[0];
    act(() => socket.emitOpen());
    act(() => socket.emitError());
    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe("stream connection failed");

    act(() => socket.onmessage({ data: "{not json" }));
    expect(result.current.error).toBe("stream connection failed");
  });

  it("resubscribes when the subscription options change", () => {
    const { rerender } = renderHook(
      ({ sessionId, filter }) =>
        useFlamegraphSocket("ws://test/ws/stream", { sessionId, filter, intervalMs: 500 }),
      { initialProps: { sessionId: "s_1", filter: "" } },
    );
    const first = FakeWebSocket.instances[0];
    act(() => first.emitOpen());
    expect(first.sent[0]).toEqual({
      type: "subscribe",
      session: "s_1",
      interval_ms: 500,
      filter: "",
    });

    rerender({ sessionId: "s_1", filter: "block" });
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(first.closed).toBe(true);
    const second = FakeWebSocket.instances[1];
    act(() => second.emitOpen());
    expect(second.sent[0]).toEqual({
      type: "subscribe",
      session: "s_1",
      interval_ms: 500,
      filter: "block",
    });
  });
});
