# Original CWA observer tests ported to strict d3/d4b contract.
# No compatibility bypass in production. See docs/unified-cwa-transport.md.
from __future__ import annotations

import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from chatgpt_web_adapter.direct_stream_reconciliation import (
    StalledStreamReconciler,
)
from chatgpt_web_adapter.direct_stream_reconciliation import (
    confirmed_answer as strict_confirmed_answer,
)
from chatgpt_web_adapter.exceptions import RequestError


def confirmed_answer(data, *, user_message_id):
    # Test-only compatibility helper. Production verifier still requires the
    # exact dispatch parent and raises on an invalid proof.
    try:
        return strict_confirmed_answer(
            data,
            conversation_id="chat",
            user_message_id=user_message_id,
            parent_message_id="old",
        )
    except (RequestError, ValueError):
        return None


def payload(*, user="user-new", final="answer", end_turn=True, channel="final"):
    def node(identifier, parent, role, text, **extra):
        return {
            "id": identifier,
            "parent": parent,
            "message": {
                "id": identifier,
                "author": {"role": role},
                "content": {"content_type": "text", "parts": [text]},
                **extra,
            },
        }

    return {
        "current_node": "assistant-new",
        "mapping": {
            "old": node("old", None, "assistant", "old"),
            user: node(user, "old", "user", "request"),
            "assistant-new": node(
                "assistant-new",
                user,
                "assistant",
                final,
                end_turn=end_turn,
                channel=channel,
                metadata={"finish_details": {"type": "stop"}},
            ),
        },
    }


def test_confirmation_requires_exact_current_branch_and_terminal_answer():
    answer = confirmed_answer(payload(), user_message_id="user-new")
    assert answer is not None
    assert (answer.message_id, answer.text) == ("assistant-new", "answer")
    assert confirmed_answer(payload(), user_message_id="other") is None
    assert confirmed_answer(payload(final=""), user_message_id="user-new") is None
    assert confirmed_answer(payload(end_turn=False), user_message_id="user-new") is None
    assert (
        confirmed_answer(payload(channel="analysis"), user_message_id="user-new")
        is None
    )


def test_confirmation_rejects_newer_user_message():
    data = payload()
    data["mapping"]["later-user"] = {
        "parent": "assistant-new",
        "message": {
            "id": "later-user",
            "author": {"role": "user"},
            "content": {"content_type": "text", "parts": ["another turn"]},
        },
    }
    data["mapping"]["later-answer"] = {
        "parent": "later-user",
        "message": {
            "id": "later-answer",
            "author": {"role": "assistant"},
            "content": {"content_type": "text", "parts": ["other"]},
            "end_turn": True,
            "metadata": {"finish_details": {"type": "stop"}},
        },
    }
    data["current_node"] = "later-answer"
    assert confirmed_answer(data, user_message_id="user-new") is None


class Process:
    def __init__(self):
        self.terminated = threading.Event()

    def poll(self):
        return 1 if self.terminated.is_set() else None

    def terminate(self):
        self.terminated.set()


class Reader:
    def __init__(self, data, status="COMPLETE"):
        self.data, self.status = data, status
        self.calls = []

    def _build_headers(self, _):
        return {}

    def _json_request(self, method, url, body, headers):
        self.calls.append(method)
        if url.endswith("/stream_status"):
            return 200, {"status": self.status}
        return 200, self.data

    def _get_conversation_payload(self, _):
        self.calls.append("GET")
        return self.data


def test_watchdog_stops_only_after_exact_readback_and_never_posts():
    process, reader = Process(), Reader(payload())
    worker = StalledStreamReconciler(
        reader,
        process,
        "chat",
        "user-new",
        "old",
        idle_seconds=0.0001,
        poll_seconds=0.001,
    )
    worker.start()
    assert process.terminated.wait(1)
    worker.stop()
    worker.thread.join(1)
    assert worker.result.text == "answer"
    assert reader.calls == ["GET", "GET"]


@pytest.mark.parametrize(
    "status,data", [("COMPLETE", payload(user="old-user")), ("IS_STREAMING", payload())]
)
def test_watchdog_leaves_unconfirmed_stream_running(status, data):
    process, reader = Process(), Reader(data, status)
    worker = StalledStreamReconciler(
        reader,
        process,
        "chat",
        "user-new",
        "old",
        idle_seconds=0.0001,
        poll_seconds=0.005,
    )
    worker.start()
    time.sleep(0.04)
    worker.stop()
    worker.thread.join(1)
    assert not process.terminated.is_set()
    assert worker.result is None
    assert all(method == "GET" for method in reader.calls)


def test_active_stream_is_not_polled():
    process, reader = Process(), Reader(payload())
    worker = StalledStreamReconciler(
        reader, process, "chat", "user-new", "old", idle_seconds=10, poll_seconds=0.005
    )
    worker.start()
    time.sleep(0.04)
    worker.stop()
    worker.thread.join(1)
    assert reader.calls == []
    assert not process.terminated.is_set()


def test_failed_readback_keeps_stream_running():
    class FailingReader(Reader):
        def _json_request(self, method, url, body, headers):
            if not url.endswith("/stream_status"):
                self.calls.append(method)
                raise TimeoutError("read timed out")
            return super()._json_request(method, url, body, headers)

    process, reader = Process(), FailingReader(payload())
    worker = StalledStreamReconciler(
        reader,
        process,
        "chat",
        "user-new",
        "old",
        idle_seconds=0.0001,
        poll_seconds=0.005,
    )
    worker.start()
    time.sleep(0.04)
    worker.stop()
    worker.thread.join(1)
    assert reader.calls
    assert worker.result is None
    assert not process.terminated.is_set()


def test_stopped_worker_cannot_terminate_after_inflight_read():
    entered, release = threading.Event(), threading.Event()

    class SlowReader(Reader):
        def _json_request(self, method, url, body, headers):
            if not url.endswith("/stream_status"):
                entered.set()
                assert release.wait(1)
                return 200, self.data
            return super()._json_request(method, url, body, headers)

    process, reader = Process(), SlowReader(payload())
    worker = StalledStreamReconciler(
        reader,
        process,
        "chat",
        "user-new",
        "old",
        idle_seconds=0.0001,
        poll_seconds=0.001,
    )
    worker.start()
    assert entered.wait(1)
    worker.stop()
    release.set()
    worker.thread.join(1)
    assert worker.result is None
    assert not process.terminated.is_set()


def test_small_page_widens_only_when_exact_user_is_missing():
    short = payload()
    del short["mapping"]["user-new"]
    del short["mapping"]["old"]
    short["page_info"] = {"has_previous_page": True}
    long = payload()

    class PagedReader(Reader):
        hints = []

        def _json_request(self, method, url, body, headers):
            hint = int(parse_qs(urlsplit(url).query)["num_turns"][0])
            self.hints.append(hint)
            return 200, short if hint == 5 else long

    reader = PagedReader(None)
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    answer = worker._read_current_branch({})
    assert answer is not None and answer.message_id == "assistant-new"
    assert reader.hints == [5, 10]


def test_visible_unfinished_user_does_not_trigger_larger_reads():
    data = payload(end_turn=False)
    data["page_info"] = {"has_previous_page": True}

    class PagedReader(Reader):
        def _json_request(self, method, url, body, headers):
            self.calls.append(int(parse_qs(urlsplit(url).query)["num_turns"][0]))
            return 200, data

    reader = PagedReader(None)
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    assert worker._read_current_branch({}) is None
    assert reader.calls == [5]


def test_complete_small_page_absent_user_is_not_proof():
    data = payload(user="old-user")
    data["page_info"] = {"has_previous_page": False}
    reader = Reader(data)
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    assert worker._read_current_branch({}) is None
    assert reader.calls == ["GET"]


def test_legacy_endpoint_fallback_remains_available():
    class LegacyReader(Reader):
        def _json_request(self, method, url, body, headers):
            self.calls.append(method)
            return (404, None) if "/conversations/" in url else (200, self.data)

    reader = LegacyReader(payload())
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    answer = worker._read_current_branch({})
    assert answer is not None and answer.message_id == "assistant-new"
    assert reader.calls == ["GET", "GET"]


def test_small_page_timeout_tries_next_bounded_read_only_hint():
    class TimeoutReader(Reader):
        def _json_request(self, method, url, body, headers):
            hint = int(parse_qs(urlsplit(url).query)["num_turns"][0])
            self.calls.append((method, hint))
            if hint == 5:
                raise RequestError("timeout", request_stage="transport_timeout")
            return 200, self.data

    reader = TimeoutReader(payload())
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    answer = worker._read_current_branch({})
    assert answer is not None and answer.message_id == "assistant-new"
    assert reader.calls == [("GET", 5), ("GET", 10)]


def test_all_read_timeouts_are_bounded_and_do_not_prove_completion():
    class TimeoutReader(Reader):
        def _json_request(self, method, url, body, headers):
            self.calls.append(int(parse_qs(urlsplit(url).query)["num_turns"][0]))
            raise RequestError("timeout", request_stage="transport_timeout")

    reader = TimeoutReader(None)
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    assert worker._read_current_branch({}) is None
    assert reader.calls == [5, 10, 20]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_and_throttle_responses_do_not_cascade(status):
    class ErrorReader(Reader):
        def _json_request(self, method, url, body, headers):
            self.calls.append(method)
            return status, None

    reader = ErrorReader(None)
    worker = StalledStreamReconciler(reader, Process(), "chat", "user-new", "old")
    assert worker._read_current_branch({}) is None
    assert reader.calls == ["GET"]
