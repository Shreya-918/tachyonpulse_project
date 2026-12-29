"""WebSocket streaming hub (T1.9).

Implements contract C4: clients subscribe to a session and receive aggregated C3
frames every ``interval_ms``. The hub is the server-side backpressure boundary:

* one broadcaster task per session rebuilds the tree from ``chunks/*.folded``;
* every client has a bounded queue, and a full queue drops the *oldest* message so a
  slow browser can never grow memory without limit or block other clients;
* a sender task emits queued messages and a heartbeat after 15 s of silence.

Layer: ``pulse.server`` (C0). Reads run files through a snapshot source; never imports
``pulse.agent``.
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

import psutil
from fastapi import WebSocket, WebSocketDisconnect

from pulse.engine.tree import TreeNode
from pulse.server.alerts import ALERT_HISTORY_LIMIT, alert_from_event

DEFAULT_INTERVAL_MS = 2000
MIN_INTERVAL_MS = 100
MAX_INTERVAL_MS = 60_000
DEFAULT_HEARTBEAT_S = 15.0
DEFAULT_QUEUE_SIZE = 16
DEFAULT_BLOCKER_POLL_S = 0.25


@dataclass(frozen=True)
class StreamSnapshot:
    """One point-in-time read of a session, ready to broadcast."""

    tree: TreeNode
    meta: dict[str, Any]
    pid: int
    status: str


class SnapshotSource(Protocol):
    """What the hub needs from the session store (implemented by SessionManager)."""

    def get_session(self, session_id: str) -> dict[str, Any]: ...

    def stream_snapshot(self, session_id: str) -> StreamSnapshot: ...

    def read_blockers(
        self, session_id: str, byte_offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]: ...


@dataclass(eq=False)
class Subscription:
    """One WebSocket client and its current subscription.

    Frames and alerts deliberately have separate bounded queues: frames are snapshots
    whose older values can be dropped, whereas alerts are discrete events that must
    survive frame backpressure.
    """

    websocket: WebSocket
    queue: asyncio.Queue[dict[str, Any]]
    alert_queue: asyncio.Queue[dict[str, Any]]
    session_id: str | None = None
    interval_s: float = DEFAULT_INTERVAL_MS / 1000
    filter_text: str = ""
    next_due: float = 0.0


def _offer(queue: asyncio.Queue[dict[str, Any]], message: dict[str, Any]) -> None:
    while True:
        try:
            queue.put_nowait(message)
            return
        except asyncio.QueueFull:
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()


def offer_latest(queue: asyncio.Queue[dict[str, Any]], message: dict[str, Any]) -> None:
    """Enqueue a frame without blocking; if full, discard the oldest queued frame."""
    _offer(queue, message)


def offer_alert(queue: asyncio.Queue[dict[str, Any]], message: dict[str, Any]) -> None:
    """Enqueue an alert on its own queue; when full, keep the newest alert history."""
    _offer(queue, message)


def filter_tree(tree: TreeNode, text: str) -> TreeNode:
    """Keep branches containing ``text`` (case-insensitive), plus their ancestors."""
    needle = text.strip().lower()
    if not needle:
        return tree

    def keep(node: TreeNode) -> TreeNode | None:
        children = [
            kept for child in node["children"] if (kept := keep(child)) is not None
        ]
        if needle in node["name"].lower() or children:
            return {"name": node["name"], "value": node["value"], "children": children}
        return None

    kept = keep(tree)
    if kept is None:
        return {"name": tree["name"], "value": 0, "children": []}
    return kept


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return psutil.Process(pid).is_running()
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:  # pragma: no cover - target owned by another user
        return True


class StreamHub:
    """Fan-out hub for live session frames."""

    def __init__(
        self,
        source: SnapshotSource,
        *,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        default_interval_ms: int = DEFAULT_INTERVAL_MS,
        min_interval_ms: int = MIN_INTERVAL_MS,
        max_interval_ms: int = MAX_INTERVAL_MS,
        blocker_poll_s: float = DEFAULT_BLOCKER_POLL_S,
        alert_history_limit: int = ALERT_HISTORY_LIMIT,
    ) -> None:
        if heartbeat_s <= 0:
            raise ValueError("heartbeat_s must be > 0")
        if queue_size <= 0:
            raise ValueError("queue_size must be > 0")
        if blocker_poll_s <= 0:
            raise ValueError("blocker_poll_s must be > 0")
        if alert_history_limit <= 0:
            raise ValueError("alert_history_limit must be > 0")
        if not (0 < min_interval_ms <= default_interval_ms <= max_interval_ms):
            raise ValueError("interval bounds must satisfy 0 < min <= default <= max")
        self.source = source
        self.heartbeat_s = float(heartbeat_s)
        self.queue_size = queue_size
        self.default_interval_ms = default_interval_ms
        self.min_interval_ms = min_interval_ms
        self.max_interval_ms = max_interval_ms
        self.blocker_poll_s = float(blocker_poll_s)
        self.alert_history_limit = alert_history_limit

        self._subscriptions: dict[str, list[Subscription]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._seq: dict[str, int] = {}
        self._notified: set[tuple[str, str]] = set()
        self._alert_history: dict[str, deque[dict[str, Any]]] = {}
        self._blocker_offsets: dict[str, int] = {}

    # ---- WebSocket lifecycle ---------------------------------------------
    async def handle(self, websocket: WebSocket) -> None:
        """Accept one client and run its receive/send loops until disconnect."""
        await websocket.accept()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self.queue_size)
        alert_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self.alert_history_limit
        )
        subscription = Subscription(
            websocket=websocket,
            queue=queue,
            alert_queue=alert_queue,
        )
        sender = asyncio.create_task(
            self._send_loop(subscription),
            name="pulse-ws-sender",
        )
        try:
            while True:
                try:
                    payload = await websocket.receive_json()
                except WebSocketDisconnect:
                    break
                except (json.JSONDecodeError, ValueError):
                    offer_latest(
                        queue,
                        {"type": "error", "message": "invalid JSON message"},
                    )
                    continue
                await self._handle_client_message(subscription, payload)
        finally:
            self.unsubscribe(subscription)
            sender.cancel()
            with suppress(asyncio.CancelledError):
                await sender
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await websocket.close()

    async def _send_loop(self, subscription: Subscription) -> None:
        websocket = subscription.websocket
        queue = subscription.queue
        alert_queue = subscription.alert_queue
        frame_get: asyncio.Task[dict[str, Any]] = asyncio.create_task(queue.get())
        alert_get: asyncio.Task[dict[str, Any]] = asyncio.create_task(alert_queue.get())
        try:
            while True:
                done, _pending = await asyncio.wait(
                    {frame_get, alert_get},
                    timeout=self.heartbeat_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    await websocket.send_json({"type": "heartbeat"})
                    continue
                # Alerts go first when both are ready; frames can always be superseded.
                if alert_get in done:
                    message = alert_get.result()
                    alert_get = asyncio.create_task(alert_queue.get())
                    await websocket.send_json(message)
                if frame_get in done:
                    message = frame_get.result()
                    frame_get = asyncio.create_task(queue.get())
                    await websocket.send_json(message)
        finally:
            for task in (frame_get, alert_get):
                task.cancel()
            await asyncio.gather(frame_get, alert_get, return_exceptions=True)

    async def _handle_client_message(
        self,
        subscription: Subscription,
        payload: object,
    ) -> None:
        if not isinstance(payload, dict):
            self._error(subscription, "message must be a JSON object")
            return

        kind = payload.get("type")
        if kind == "unsubscribe":
            self.unsubscribe(subscription)
            return
        if kind != "subscribe":
            self._error(subscription, "unknown message type")
            return

        session_id = payload.get("session")
        if not isinstance(session_id, str) or not session_id:
            self._error(subscription, "subscribe requires a session id")
            return

        interval_ms = payload.get("interval_ms", self.default_interval_ms)
        if (
            isinstance(interval_ms, bool)
            or not isinstance(interval_ms, int)
            or not (self.min_interval_ms <= interval_ms <= self.max_interval_ms)
        ):
            self._error(
                subscription,
                f"interval_ms must be an integer between {self.min_interval_ms} "
                f"and {self.max_interval_ms}",
            )
            return

        filter_text = payload.get("filter", "")
        if filter_text is None:
            filter_text = ""
        if not isinstance(filter_text, str):
            self._error(subscription, "filter must be a string")
            return

        try:
            await asyncio.to_thread(self.source.get_session, session_id)
        except LookupError:
            self._error(subscription, "session not found")
            return
        except RuntimeError as exc:
            self._error(subscription, str(exc))
            return

        self.unsubscribe(subscription)
        subscription.session_id = session_id
        subscription.interval_s = interval_ms / 1000.0
        subscription.filter_text = filter_text
        subscription.next_due = asyncio.get_running_loop().time()
        self._subscribe(subscription)

    # ---- subscription registry -------------------------------------------
    def _subscribe(self, subscription: Subscription) -> None:
        session_id = subscription.session_id
        if session_id is None:
            return
        self._subscriptions.setdefault(session_id, []).append(subscription)
        # Replay the session's bounded alert history to a late subscriber. Existing
        # subscribers already received these alerts when they were first polled.
        history = self._alert_history.get(session_id)
        if history:
            for alert in list(history):
                offer_alert(subscription.alert_queue, alert)
        wake = self._wake.setdefault(session_id, asyncio.Event())
        wake.set()
        task = self._tasks.get(session_id)
        if task is None or task.done():
            self._tasks[session_id] = asyncio.create_task(
                self._run_session(session_id),
                name=f"pulse-ws-{session_id}",
            )

    def unsubscribe(self, subscription: Subscription) -> None:
        session_id = subscription.session_id
        if session_id is None:
            return
        subscription.session_id = None
        subscriptions = self._subscriptions.get(session_id)
        if not subscriptions:
            return
        with suppress(ValueError):
            subscriptions.remove(subscription)
        if subscriptions:
            return

        self._subscriptions.pop(session_id, None)
        task = self._tasks.pop(session_id, None)
        if task is not None:
            task.cancel()
        wake = self._wake.pop(session_id, None)
        if wake is not None:
            wake.set()
        self._seq.pop(session_id, None)
        self._notified = {key for key in self._notified if key[0] != session_id}

    # ---- broadcaster ------------------------------------------------------
    async def _run_session(self, session_id: str) -> None:
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        next_alert_due = loop.time()
        try:
            while True:
                subscriptions = self._subscriptions.get(session_id)
                if not subscriptions:
                    return

                now = loop.time()
                # Blocker polling runs on its own cadence, independent of the frame
                # interval, so a 60 s frame subscription still gets <1 s alerts.
                if next_alert_due <= now:
                    await self._poll_blockers_once(session_id)
                    next_alert_due = loop.time() + self.blocker_poll_s
                    continue

                due = [sub for sub in subscriptions if sub.next_due <= now]
                if due:
                    await self._broadcast_once(session_id, due, now)
                    continue

                next_due = min([next_alert_due] + [sub.next_due for sub in subscriptions])
                timeout = max(0.0, next_due - loop.time())
                wake = self._wake.setdefault(session_id, asyncio.Event())
                try:
                    await asyncio.wait_for(wake.wait(), timeout=timeout)
                except TimeoutError:
                    pass
                wake.clear()
        finally:
            if self._tasks.get(session_id) is current:
                self._tasks.pop(session_id, None)

    async def _poll_blockers_once(self, session_id: str) -> None:
        reader = getattr(self.source, "read_blockers", None)
        if reader is None:
            return
        offset = self._blocker_offsets.get(session_id, 0)
        current = asyncio.current_task()
        try:
            events, new_offset = await asyncio.to_thread(reader, session_id, offset)
        except LookupError:
            return
        except RuntimeError:
            return
        # A resubscribe may have replaced this broadcaster while the read was in
        # flight; the stale task must not emit duplicates or move the new task's offset.
        if current is not None and self._tasks.get(session_id) is not current:
            return
        self._blocker_offsets[session_id] = int(new_offset)
        if not events:
            return
        history = self._alert_history.get(session_id)
        if history is None:
            history = deque(maxlen=self.alert_history_limit)
            self._alert_history[session_id] = history
        seen = {alert["id"] for alert in history}
        subscriptions = list(self._subscriptions.get(session_id, []))
        for event in events:
            alert = alert_from_event(event, session_id)
            if alert is None:
                continue
            alert_id = alert["id"]
            if alert_id in seen:
                continue
            seen.add(alert_id)
            history.append(alert)
            for subscription in subscriptions:
                offer_alert(subscription.alert_queue, alert)

    async def _broadcast_once(
        self,
        session_id: str,
        due: list[Subscription],
        now: float,
    ) -> None:
        try:
            snapshot = await asyncio.to_thread(self.source.stream_snapshot, session_id)
        except LookupError:
            self._broadcast_error(session_id, "session not found")
            self._reschedule(due, now)
            return
        except RuntimeError as exc:
            self._broadcast_error(session_id, str(exc))
            self._reschedule(due, now)
            return

        seq = self._seq.get(session_id, 0) + 1
        self._seq[session_id] = seq
        for subscription in due:
            tree = (
                filter_tree(snapshot.tree, subscription.filter_text)
                if subscription.filter_text
                else snapshot.tree
            )
            offer_latest(
                subscription.queue,
                {
                    "type": "frame",
                    "seq": seq,
                    "tree": tree,
                    "meta": dict(snapshot.meta),
                },
            )
            subscription.next_due = now + subscription.interval_s
        self._check_terminal_state(session_id, snapshot)

    def _reschedule(self, due: list[Subscription], now: float) -> None:
        for subscription in due:
            subscription.next_due = now + max(subscription.interval_s, 1.0)

    def _check_terminal_state(self, session_id: str, snapshot: StreamSnapshot) -> None:
        if snapshot.status in ("failed", "empty"):
            key = (session_id, snapshot.status)
            if key not in self._notified:
                self._notified.add(key)
                message = "capture failed" if snapshot.status == "failed" else "capture empty"
                self._broadcast_error(session_id, message)
            return
        if snapshot.status != "complete" and not _pid_alive(snapshot.pid):
            key = (session_id, "target-exited")
            if key not in self._notified:
                self._notified.add(key)
                self._broadcast_error(session_id, "target exited")

    def _broadcast_error(self, session_id: str, message: str) -> None:
        for subscription in self._subscriptions.get(session_id, []):
            self._error(subscription, message)

    @staticmethod
    def _error(subscription: Subscription, message: str) -> None:
        offer_latest(
            subscription.queue,
            {"type": "error", "message": message},
        )

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        self._subscriptions.clear()
        self._wake.clear()
        self._seq.clear()
        self._notified.clear()
        self._alert_history.clear()
        self._blocker_offsets.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
