"""Process-local wake hints for durable conversation event replay.

The database is the source of truth.  This condition only prevents a live SSE
consumer from polling while it waits for the next committed sequence.  A
generation snapshot taken before the replay query closes the query/wait race:
if a commit lands between those operations, ``wait`` returns immediately.
"""

from __future__ import annotations

import threading
from typing import Self

from conversation_adapters.base import NORMALIZED_EVENTS

# Every conversation_events writer validates against this vocabulary. The UI
# listener contract is bound to it so adding a type requires a listener.
CONVERSATION_EVENT_TYPES = NORMALIZED_EVENTS | frozenset(
    {
        "conversation.created",
        "conversation.updated",
        "conversation.renamed",
        "conversation.close.requested",
        "conversation.closed",
        "conversation.reopened",
        "message.accepted",
        # Engine-added: the dispatched text of this message carried the
        # re-ground line after a compaction (Feature #95). The stored
        # message body is the operator's text, unchanged.
        "message.reground",
        # Live steering (decision #496): ``steered`` records that the chat's
        # running turn read this queued message (the event's run); the
        # message ends with that run. ``steer.failed`` records a delivery
        # that could not be proven either way: the message is failed and
        # never resent.
        "message.steered",
        "message.steer.failed",
        # The manual compact button (Feature #95). ``requested`` records the
        # engine-initiated request; a press then ends in a
        # ``context.compacted`` marker, in ``failed`` (the harness refused or
        # the request broke), or in ``not_reported`` (the harness finished
        # without saying it compacted).
        "compaction.requested",
        "compaction.failed",
        "compaction.not_reported",
        "run.resumed",
        "run.interrupt.requested",
        "run.unknown",
        "run.deferred",
        "run.reaped",
        "run.process.snapshot",
        "run.process.ended",
    }
)


def require_event_type(event_type: str) -> str:
    """Reject unlisted types before they can enter durable event replay."""
    if event_type not in CONVERSATION_EVENT_TYPES:
        raise ValueError(f"unsupported conversation event type: {event_type}")
    return event_type


_LOCK = threading.Lock()


class _ChatWake:
    def __init__(self) -> None:
        self.condition = threading.Condition(_LOCK)
        self.generation = 0
        self.listeners = 0


_ACTIVE: dict[str, _ChatWake] = {}


class Subscription:
    """One SSE listener's lifetime, including its replay queries and waits."""

    def __init__(self, conversation_id: str) -> None:
        self._conversation_id = conversation_id
        self._closed = False
        with _LOCK:
            state = _ACTIVE.get(conversation_id)
            if state is None:
                state = _ACTIVE[conversation_id] = _ChatWake()
            state.listeners += 1
            self._state = state

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def generation(self) -> int:
        with _LOCK:
            return self._state.generation

    def wait(self, after: int, timeout: float) -> int:
        state = self._state
        with state.condition:
            state.condition.wait_for(
                lambda: self._closed or state.generation != after,
                timeout=max(0.0, timeout),
            )
            return state.generation

    def close(self) -> None:
        state = self._state
        with state.condition:
            if self._closed:
                return
            self._closed = True
            state.listeners -= 1
            if state.listeners == 0:
                del _ACTIVE[self._conversation_id]
            # asyncio.to_thread cancellation does not stop its worker. Wake
            # any wait belonging to this listener as soon as it disconnects.
            state.condition.notify_all()


def notify(conversation_id: str) -> int:
    with _LOCK:
        state = _ACTIVE.get(conversation_id)
        if state is None:
            return 0
        state.generation += 1
        state.condition.notify_all()
        return state.generation
