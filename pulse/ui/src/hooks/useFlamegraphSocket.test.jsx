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

  function alertMessage(id, session = "s_1") {
    return {
      type: "alert",
      id,
      session,
      kind: "event_loop_block",
      severity: "medium",
      evidence: {
        file: "app.py",
        line: 18,
        blocked_ms: 51.2,
        coro: "block",
        co_qualname: "block",
        threshold_ms: 20,
        thread_id: 1,
        task: "Task-1",
        await_chain: ["block"],
        await_chain_qualnames: ["block"],
        await_chain_files: ["app.py"],
        ts: "2026-12-28T10:00:00Z",
      },
    };
  }

  it("collects alerts for the subscribed session, deduped and capped at 200", () => {
    const { result } = renderHook(() =>
      useFlamegraphSocket("ws://test/ws/stream", { sessionId: "s_1" }),
    );
    const socket = FakeWebSocket.instances[0];
    act(() => socket.emitOpen());
    act(() => socket.emitMessage(alertMessage("blk_1")));
    act(() => socket.emitMessage(alertMessage("blk_1")));
    act(() => socket.emitMessage(alertMessage("blk_other", "s_2")));
    expect(result.current.alerts).toHaveLength(1);
    expect(result.current.alerts[0].id).toBe("blk_1");

    act(() =>
      socket.emitMessage({
        type: "frame",
        seq: 1,
        tree: { name: "root", value: 1, children: [] },
        meta: {},
      }),
    );
    expect(result.current.alerts).toHaveLength(1);
    expect(result.current.frame.seq).toBe(1);

    for (let index = 2; index <= 205; index += 1) {
      act(() => socket.emitMessage(alertMessage(`blk_${index}`)));
    }
    expect(result.current.alerts).toHaveLength(200);
    expect(result.current.alerts[0].id).toBe("blk_6");
    expect(result.current.alerts[199].id).toBe("blk_205");
  });

  it("clears alerts when the subscribed session changes", () => {
    const { result, rerender } = renderHook(
      ({ sessionId }) => useFlamegraphSocket("ws://test/ws/stream", { sessionId }),
      { initialProps: { sessionId: "s_1" } },
    );
    const first = FakeWebSocket.instances[0];
    act(() => first.emitOpen());
    act(() => first.emitMessage(alertMessage("blk_1", "s_1")));
    expect(result.current.alerts).toHaveLength(1);

    rerender({ sessionId: "s_2" });
    expect(result.current.alerts).toEqual([]);
    const second = FakeWebSocket.instances[1];
    act(() => second.emitOpen());
    act(() => second.emitMessage(alertMessage("blk_2", "s_2")));
    expect(result.current.alerts.map((alert) => alert.id)).toEqual(["blk_2"]);
  });
});
