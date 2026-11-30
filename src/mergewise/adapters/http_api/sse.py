"""Server-Sent Events: a small in-process bus. Every event is `event: <name>\\ndata: <json>\\n\\n`, so every event,
the last one included, ends with a blank line (clients dispatch an event only there)."""
import json
import queue
import threading

HEARTBEAT_S = 15
EVENT_NAMES = ("state-changed", "review-started", "review-finished", "tick")


def format_event(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(', ', ': '))}\n\n".encode()


HEARTBEAT = b": ping\n\n"


class EventBus:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, name: str, data: dict | None = None) -> None:
        if name not in EVENT_NAMES:
            raise ValueError(f"unknown event {name!r}")
        chunk = format_event(name, data or {})
        with self._lock:
            for q in list(self._subscribers):
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass  # a stalled client misses events; it re-fetches /state on the next one
