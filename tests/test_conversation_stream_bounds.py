"""Synthetic stdio and SSE wake fixtures for conversation retention bounds."""

from __future__ import annotations

import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))

import conversation_events
from conversation_adapters import (
    AdapterError,
    CodexAdapter,
    ConversationContext,
    JsonLineRpcProcess,
    codex,
)
from conversation_adapters.base import STEER_ACCEPTED, SteerTaken
from conversation_broker import ConversationBroker

# A single synthetic app-server process per test. It sends notifications and
# replies on the same pipe, including notifications before a turn/start reply.
APP_SERVER = r'''
import json
import sys


def emit(message):
    print(json.dumps(message), flush=True)


def reply(request, result=None):
    emit({"id": request["id"], "result": result or {}})


def event(method, **params):
    emit({"method": method, "params": {"threadId": "thread", "turnId": "turn", **params}})


def burst(count, size):
    for i in range(count):
        event("item/agentMessage/delta", delta=f"{i:05d}:" + "x" * size)


for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    params = request["params"]
    if method == "initialized":
        continue
    if method in {"thread/start", "thread/resume"}:
        event("thread/started", thread={"id": "thread", "turns": ["x" * 100000]})
        reply(request, {"thread": {"id": "thread"}})
    elif method == "turn/start":
        burst(1025, 1)
        reply(request, {"turn": {"id": "turn"}})
    elif method == "turn/steer":
        item = {"type": "userMessage", "id": "user", "clientId": params["clientUserMessageId"],
                "content": [{"text": "x" * 100000}]}
        event("item/started", item=item)
        event("item/completed", item=item)
        reply(request, {"turnId": "turn"})
    elif method == "turn/interrupt":
        event("turn/completed", turn={"id": "turn", "status": "interrupted", "items": ["x" * 100000]})
        reply(request)
    elif method == "thread/compact/start":
        event("turn/started", turn={"id": "turn"})
        event("item/started", item={"type": "contextCompaction", "id": "compaction"})
        event("thread/tokenUsage/updated", tokenUsage={"last": {"totalTokens": 25}})
        event("item/completed", item={"type": "contextCompaction", "id": "compaction"})
        event("turn/completed", turn={"id": "turn", "status": "completed"})
        reply(request)
    elif method == "thread/read":
        reply(request, {"thread": {"id": "thread", "turns": ["x" * 100000]}})
    elif method == "burst":
        burst(params["count"], params["size"])
        reply(request)
    elif method == "flood":
        reply(request)
        burst(params["count"], params["size"])
    elif method == "hold":
        event("item/agentMessage/delta", delta="holding request")
        # Leave this RPC unanswered while reading subsequent control calls.
    elif method == "malformed":
        print("invalid JSON", flush=True)
    elif method == "eof":
        sys.exit(0)
    elif method == "reply_then_eof":
        reply(request)
        reply(request)  # a duplicate response may race EOF and the caller
        sys.exit(0)
    else:
        reply(request)
'''


@pytest.fixture
def rpc(tmp_path):
    process = JsonLineRpcProcess(
        argv=[sys.executable, "-u", "-c", APP_SERVER],
        cwd=tmp_path,
        env={},
        timeout=5,
        notification_filter=codex._stream_notification,
    )
    try:
        yield process
    finally:
        process.close()
        assert process.process.poll() is not None
        assert not process._reader.is_alive()
        assert not process._stderr_reader.is_alive()
        assert not process._notifications
        assert process._notification_bytes == 0
        assert not process._pending


@pytest.mark.parametrize("resumed", [False, True])
def test_startup_burst_steer_and_stop_with_stalled_consumer(rpc, tmp_path, resumed):
    adapter = CodexAdapter(rpc=rpc)
    context = ConversationContext(worktree=tmp_path)
    turn = adapter.resume("thread", context, "hello") if resumed else adapter.start(context, "hello")
    assert turn.run_ref == "turn"
    assert len(rpc._notifications) == 1025
    # The stream has not been started. Both control calls must still work,
    # including a steer's read evidence preceding its acknowledgement.
    result = adapter.steer(turn, "steer", client_ref="client")
    assert result.outcome == STEER_ACCEPTED
    assert adapter.interrupt(turn).acknowledged
    # The large duplicated native snapshots never enter the backlog in full.
    assert rpc._notification_bytes < 150_000
    events = list(adapter.stream(turn))
    assert [event.payload["text"] for event in events if getattr(event, "type", None) == "assistant.delta"] == [
        f"{i:05d}:x" for i in range(1025)
    ]
    assert [event for event in events if isinstance(event, SteerTaken)] == [SteerTaken("client")]
    assert events[-1].type == "run.interrupted"
    assert rpc._notification_bytes == 0
    assert rpc.request("thread/read", {})["thread"]["turns"] == ["x" * 100000]


def test_compaction_notifications_before_reply(rpc, tmp_path):
    adapter = CodexAdapter(rpc=rpc)
    turn = adapter.compact("thread", ConversationContext(worktree=tmp_path))
    events = list(adapter.stream(turn))
    assert turn.run_ref == "turn"
    assert [event.type for event in events] == [
        "session.started", "run.started", "context.compacted", "run.completed",
    ]
    assert rpc._notification_bytes == 0


@pytest.mark.parametrize("size", [1, 8192])
def test_stalled_consumer_overload_is_bounded_and_ordered(rpc, size):
    # The reply after the burst cannot be reached without crossing a limit.
    # Failure must arrive via the control path even with zero consumption.
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        rpc.request("burst", {"count": 8192, "size": size})
    rpc._reader.join(timeout=3)
    assert not rpc._reader.is_alive()
    assert rpc.process.poll() is not None
    queued = len(rpc._notifications)
    size_bytes = rpc._notification_bytes
    assert size_bytes == sum(map(len, rpc._notifications))
    assert 0 < queued <= codex.NOTIFICATION_MAX_COUNT
    assert 0 < size_bytes <= codex.NOTIFICATION_MAX_BYTES
    print(f"8192 notifications with {size}-byte bodies: retained {queued} frames, {size_bytes} bytes")
    if size == 1:
        assert queued == codex.NOTIFICATION_MAX_COUNT
    else:
        assert queued < codex.NOTIFICATION_MAX_COUNT
        assert size_bytes + len(rpc._notifications[-1]) > codex.NOTIFICATION_MAX_BYTES
    for i in range(queued):
        assert rpc.next_notification(0)["params"]["delta"] == f"{i:05d}:" + "x" * size
    assert rpc._notification_bytes == 0
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        next(rpc.notifications())
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        rpc.request("turn/interrupt", {})


def test_overload_wakes_concurrent_pending_rpc(rpc):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rpc.request, "hold", {})
        assert rpc.next_notification(2)["params"]["delta"] == "holding request"
        assert not future.done()
        # The second request's reply is dispatched before its burst, even
        # while the first caller and the notification consumer are stalled.
        assert rpc.request("flood", {"count": 8192, "size": 8192}) == {}
        with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
            future.result(timeout=3)


def test_one_oversized_notification_is_rejected(rpc):
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        rpc.request("burst", {"count": 1, "size": codex.NOTIFICATION_MAX_BYTES})
    assert not rpc._notifications
    assert rpc._notification_bytes == 0


def test_adapter_overload_surfaces_in_stream_and_reconciliation(rpc, tmp_path):
    adapter = CodexAdapter(rpc=rpc)
    context = ConversationContext(worktree=tmp_path)
    turn = adapter.start(context, "hello")
    rpc.request("flood", {"count": 8192, "size": 8192})
    rpc._reader.join(timeout=3)
    assert not rpc._reader.is_alive()
    count = len(rpc._notifications)
    # The broker can persist the admitted prefix and then reconcile its
    # uncertain native outcome. The same actionable error reaches that path.
    stream = iter(adapter.stream(turn))
    assert next(stream).type == "session.started"
    for _ in range(count):
        assert next(stream).type == "assistant.delta"
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        next(stream)
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        adapter.reconcile(turn, context)


def test_overload_with_broker_producer_blocked_on_its_queue(rpc, tmp_path):
    adapter = CodexAdapter(rpc=rpc)
    turn = adapter.start(ConversationContext(worktree=tmp_path), "hello")
    items = queue.Queue(maxsize=1024)
    stopped = threading.Event()
    producer = threading.Thread(
        target=ConversationBroker._produce_stream,
        args=(lambda: adapter.stream(turn), items, stopped),
        daemon=True,
    )
    producer.start()
    try:
        deadline = time.monotonic() + 2
        while not items.full() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert items.full()
        rpc.request("flood", {"count": 8192, "size": 8192})
        rpc._reader.join(timeout=3)
        assert not rpc._reader.is_alive()
        assert rpc.process.poll() is not None
        assert items.qsize() == 1024
        assert rpc._notification_bytes <= codex.NOTIFICATION_MAX_BYTES
    finally:
        stopped.set()
        rpc.close()
        producer.join(timeout=2)
        assert not producer.is_alive()


def test_overload_after_reply_terminates_without_a_consumer(rpc):
    rpc.request("flood", {"count": 8192, "size": 8192})
    rpc._reader.join(timeout=3)
    assert not rpc._reader.is_alive()
    assert rpc.process.poll() is not None
    assert rpc._notification_bytes <= codex.NOTIFICATION_MAX_BYTES
    # Close can abandon the prefix explicitly and release the bytes without
    # requiring an iterator to drain them after the broker has stopped.
    rpc.close()
    assert rpc._notification_bytes == 0
    with pytest.raises(AdapterError, match=codex.NOTIFICATION_OVERLOAD):
        rpc.next_notification(0)


@pytest.mark.parametrize("method,code", [
    ("malformed", "HARNESS_PROTOCOL_ERROR"), ("eof", "HARNESS_UNAVAILABLE"),
])
def test_transport_failure_wakes_pending_control_and_consumer(rpc, method, code):
    # Full queue at the count limit, yet the response and later stream
    # failure can both be delivered without waiting for any consumer.
    rpc.request("burst", {"count": codex.NOTIFICATION_MAX_COUNT, "size": 1})
    with pytest.raises(AdapterError, match=code):
        rpc.request(method, {})
    with pytest.raises(AdapterError, match=code):
        rpc.request("turn/interrupt", {})
    for i in range(codex.NOTIFICATION_MAX_COUNT):
        assert rpc.next_notification(0)["params"]["delta"] == f"{i:05d}:x"
    with pytest.raises(AdapterError, match=code):
        rpc.next_notification(0)


def test_eof_does_not_block_behind_a_delivered_reply(rpc):
    assert rpc.request("reply_then_eof", {}) == {}
    rpc._reader.join(timeout=3)
    assert not rpc._reader.is_alive()
    assert list(rpc.notifications()) == []


def test_close_wakes_a_blocked_consumer(rpc):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: list(rpc.notifications()))
        rpc.close()
        assert future.result(timeout=3) == []


def test_notification_state_tracks_only_active_chats():
    for i in range(10_000):
        chat = f"synthetic-{i}"
        assert conversation_events.notify(chat) == 0
        with conversation_events.Subscription(chat) as subscription:
            assert subscription.generation() == 0
            assert conversation_events.notify(chat) == 1
            assert subscription.wait(0, 0) == 1
    assert conversation_events._ACTIVE == {}
    print("10000 distinct chats, with and without listeners: 0 retained wake entries")


def test_notify_between_query_and_wait_with_concurrent_listeners():
    with (
        conversation_events.Subscription("a") as first,
        conversation_events.Subscription("a") as second,
        conversation_events.Subscription("b") as unrelated,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        observed = first.generation()
        assert second.generation() == observed
        # All three listeners captured a generation before querying their DB.
        # Notify while the first is still between its query and wait.
        second_wait = pool.submit(second.wait, observed, 5)
        unrelated_wait = pool.submit(unrelated.wait, unrelated.generation(), 5)
        conversation_events.notify("a")
        assert first.wait(observed, 0) != observed
        assert second_wait.result(timeout=1) != observed
        assert not unrelated_wait.done()
        first.close()
        assert conversation_events.notify("a") == 2
        assert second.generation() == 2
        unrelated.close()
        assert unrelated_wait.result(timeout=1) == 0
    assert conversation_events._ACTIVE == {}


def test_subscription_close_releases_an_existing_wait():
    entered = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with conversation_events.Subscription("chat") as old:
            def wait():
                entered.set()
                return old.wait(0, 10)

            future = pool.submit(wait)
            assert entered.wait(1)
        with conversation_events.Subscription("chat") as new:
            assert conversation_events.notify("chat") == 1
            assert future.result(timeout=1) == 0
            assert new.generation() == 1
    assert conversation_events._ACTIVE == {}
