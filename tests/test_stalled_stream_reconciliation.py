"""No network, auth, or real subprocess: exercise exact recovery and cancellation."""

import io
import json
from copy import deepcopy
from pathlib import Path
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import test_dispatch_identity as dispatch
from test_strict_canonical_finality import final
from test_strict_canonical_finality import payload as base_payload

from chatgpt_web_adapter.direct_stream_reconciliation import (
    ReconciledAnswer,
    StalledStreamReconciler,
    confirmed_answer,
)
from chatgpt_web_adapter.exceptions import RequestError
from chatgpt_web_adapter.response_integrity import CanonicalTurnError


def payload(user="user", parent="parent"):
    p = base_payload()
    p["mapping"]["parent-node"] = {
        "parent": None,
        "message": {
            "id": parent,
            "author": {"role": "assistant"},
        },
    }
    p["mapping"]["user-node"]["parent"] = "parent-node"
    p["mapping"]["user-node"]["message"]["id"] = user
    return p


def answer(p):
    return confirmed_answer(
        p, conversation_id="chat", user_message_id="user", parent_message_id="parent"
    )


class ConfirmationTests(TestCase):
    def test_exact_current_and_parent(self):
        self.assertEqual(answer(payload()), ReconciledAnswer("final", "exact text\n"))

    def test_reject_wrong_or_missing_parent(self):
        for p in (payload(parent="other"), base_payload()):
            with self.subTest(p=p), self.assertRaises(ValueError):
                answer(p)

    def test_reject_wrong_conversation(self):
        for key in ("conversation_id", "id"):
            p = payload()
            p[key] = "other"
            with self.subTest(key=key), self.assertRaises(ValueError):
                answer(p)

    def test_reject_wrong_or_new_user(self):
        with self.assertRaises(CanonicalTurnError):
            answer(payload(user="other"))
        p = payload()
        p["mapping"]["new-user"] = {
            "parent": "user-node",
            "message": {"id": "other", "author": {"role": "user"}},
        }
        p["mapping"]["final-node"]["parent"] = "new-user"
        with self.assertRaises(CanonicalTurnError):
            answer(p)

    def test_reject_truncated_incomplete_hidden_and_conflicting_final(self):
        updates = (
            {"end_turn": False},
            {"channel": "analysis"},
            {"metadata": {"finish_details": {"type": "length"}}},
            {"finish_reason": "length"},
            {"content": {"content_type": "text", "parts": [""]}},
        )
        for update in updates:
            p = payload()
            final(p).update(update)
            with self.subTest(update=update), self.assertRaises(CanonicalTurnError):
                answer(p)

    def test_duplicate_branch_identity(self):
        p = payload()
        duplicate = deepcopy(final(p))
        p["mapping"]["duplicate"] = {"parent": "user-node", "message": duplicate}
        p["mapping"]["final-node"]["parent"] = "duplicate"
        with self.assertRaises(ValueError):
            answer(p)

    def test_multi_segment_exact_text(self):
        p = payload()
        m = deepcopy(final(p))
        m.update(id="prior", end_turn=False)
        m["content"]["parts"] = ["prefix "]
        m["metadata"] = {}
        p["mapping"]["prior"] = {"parent": "user-node", "message": m}
        p["mapping"]["final-node"]["parent"] = "prior"
        self.assertEqual(answer(p).text, "prefix exact text\n")


class Process:
    def __init__(self):
        self.terminated = Event()
        self.count = 0
        self.exited = False

    def poll(self):
        return 1 if self.terminated.is_set() or self.exited else None

    def terminate(self):
        self.count += 1
        self.terminated.set()


class Reader:
    def __init__(self, p=None, status="COMPLETE"):
        self.p = p if p is not None else payload()
        self.status = status
        self.calls = []

    def _build_headers(self, h):
        return h

    def _json_request(self, method, url, body, headers):
        self.calls.append((method, url, body))
        if url.endswith("/stream_status"):
            return 200, {"status": self.status}
        return 200, self.p


def worker(reader, process, **kw):
    settings = dict(idle_seconds=0.001, poll_seconds=0.002, max_polls=1)
    settings.update(kw)
    return StalledStreamReconciler(
        reader, process, "chat", "user", "parent", **settings
    )


class ObserverTests(TestCase):
    def run_worker(self, w):
        w.start()
        self.addCleanup(w.stop)
        w.thread.join(2)
        self.assertFalse(w.thread.is_alive())

    def test_success_exact_get_only_once(self):
        r, p = Reader(), Process()
        w = worker(r, p)
        self.run_worker(w)
        self.assertEqual(w.result, ReconciledAnswer("final", "exact text\n"))
        self.assertEqual(p.count, 1)
        self.assertEqual(len(r.calls), 2)
        self.assertTrue(
            all(method == "GET" and body is None for method, _, body in r.calls)
        )

    def test_incomplete_status_never_reads_answer(self):
        r, p = Reader(status="IS_STREAMING"), Process()
        w = worker(r, p, max_polls=3)
        self.run_worker(w)
        self.assertEqual(len(r.calls), 3)
        self.assertTrue(all(url.endswith("stream_status") for _, url, _ in r.calls))
        self.assertIsNone(w.result)
        self.assertEqual(p.count, 0)

    def test_active_stream_and_stopped_worker_do_not_poll(self):
        r, p = Reader(), Process()
        w = worker(r, p, idle_seconds=10)
        w.start()
        self.addCleanup(w.stop)
        for _ in range(3):
            w.activity()
            self.assertFalse(p.terminated.wait(0.005))
        w.stop()
        w.thread.join(1)
        self.assertEqual(r.calls, [])
        self.assertEqual(p.count, 0)

    def test_malformed_and_wrong_turn_never_terminate(self):
        for data in ({}, payload(user="wrong"), payload(parent="wrong")):
            r, p = Reader(data), Process()
            w = worker(r, p)
            self.run_worker(w)
            self.assertEqual(p.count, 0)
            self.assertIsNone(w.result)

    def test_bounded_transient_read_failures(self):
        r, p = Reader(), Process()
        r._json_request = Mock(side_effect=TimeoutError())
        w = worker(r, p, max_polls=3)
        self.run_worker(w)
        self.assertEqual(r._json_request.call_count, 3)
        self.assertIsNone(w.result)
        self.assertEqual(p.count, 0)

    def test_legacy_404_fallback_is_read_only(self):
        r, p = Reader(), Process()
        original = r._json_request

        def read(method, url, body, headers):
            if "/conversations/" in url:
                r.calls.append((method, url, body))
                return 404, None
            return original(method, url, body, headers)

        r._json_request = read
        w = worker(r, p)
        self.run_worker(w)
        self.assertEqual(p.count, 1)
        self.assertEqual(len(r.calls), 3)
        self.assertTrue(all(m == "GET" for m, _, _ in r.calls))

    def test_flat_canonical_branch(self):
        p = payload()
        flat = {
            "conversation_id": "chat",
            "current_node": "final",
            "messages": [
                p["mapping"][key]["message"]
                for key in ("parent-node", "user-node", "final-node")
            ],
        }
        r, proc = Reader(flat), Process()
        w = worker(r, proc)
        self.run_worker(w)
        self.assertEqual(w.result.message_id, "final")

    def test_inflight_stop_activity_and_process_exit_fences(self):
        for action in ("stop", "activity", "exit"):
            with self.subTest(action=action):
                entered, release = Event(), Event()
                r, p = Reader(), Process()
                w = worker(r, p)
                original = r._json_request

                def read(*args):
                    if not args[1].endswith("stream_status"):
                        entered.set()
                        self.assertTrue(release.wait(1))
                    return original(*args)

                r._json_request = read
                w.start()
                try:
                    self.assertTrue(entered.wait(1))
                    if action == "stop":
                        w.stop()
                    elif action == "activity":
                        w.activity()
                    else:
                        p.exited = True
                finally:
                    release.set()
                    w.thread.join(2)
                    w.stop()
                self.assertFalse(w.thread.is_alive())
                self.assertIsNone(w.result)
                self.assertEqual(p.count, 0)

    def test_failed_terminate_not_a_success(self):
        r, p = Reader(), Process()
        p.terminate = Mock(side_effect=OSError())
        w = worker(r, p)
        self.run_worker(w)
        p.terminate.assert_called_once()
        self.assertIsNone(w.result)


class IntegrationTests(TestCase):
    def setUp(self):
        dispatch.DispatchTests.setUp(self)

    def test_opt_in_contract_rejects_unsupported_before_bootstrap(self):
        for opts in (
            {},
            {"verify_final_text": True},
            {"verify_final_text": True, "conversation": "chat", "temporary": True},
            {"verify_final_text": True, "conversation": "chat", "media": []},
            {"verify_final_text": True, "conversation": "chat", "deep_research": True},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.client.send("fixture", reconcile_stalled_stream=True, **opts)
        self.boot.assert_not_called()

    def test_default_disabled_and_temporary_never_start(self):
        self.assertIsNone(
            self.client._start_stalled_stream_reconciler(
                Process(), "chat", "user", "parent", False
            )
        )
        self.client._reconcile_stalled_stream = True
        self.assertIsNone(
            self.client._start_stalled_stream_reconciler(
                Process(), "chat", "user", "parent", True
            )
        )
        self.assertIsNone(
            self.client._start_stalled_stream_reconciler(
                Process(), None, "user", "parent", False
            )
        )

    def test_missing_prepared_identity_blocks_opt_in(self):
        self.client.attach_conversation = Mock()
        with patch(
            "chatgpt_web_adapter.client.ChatGPTWebClient.send",
            return_value=dispatch.response(),
        ):
            with self.assertRaisesRegex(RequestError, "event missing"):
                self.client.send(
                    "fixture",
                    conversation={
                        "conversation_id": "chat",
                        "parent_message_id": "parent",
                    },
                    verify_final_text=True,
                    reconcile_stalled_stream=True,
                )
        self.assertFalse(self.client._reconcile_stalled_stream)

    def exercise_core(
        self,
        *,
        streamed="",
        status=200,
        observer_result=True,
        stale=False,
        actual_worker=False,
        second_read_mutation=None,
    ):
        c = dispatch.DispatchTests.core_harness(self)
        c._update_cookies_from_text = Mock()
        c._get_conversation_payload = Mock()
        c._capture_message_diagnostics = Mock()
        captured = {}
        events = []
        tokens = []
        proc = Process()
        proc.stderr = io.BytesIO(b"")
        proc.wait = Mock(return_value=1)
        observer = Mock()
        observer.result = (
            ReconciledAnswer("final", "exact text\n") if observer_result else None
        )

        def build(method, url, headers, header_path, body_path, **kwargs):
            captured.update(json.loads(Path(body_path).read_text(encoding="utf-8")))
            Path(header_path).write_text(
                f"HTTP/1.1 {status} OK\r\n\r\n", encoding="utf-8"
            )
            return ["fixture-no-process"]

        c._build_curl_command.side_effect = build
        proc.stdout = io.BytesIO(b'data: {"fixture":true}\n' if streamed else b"")

        class BlockedStream:
            def readline(self):
                if not proc.terminated.wait(2):
                    raise AssertionError("observer did not release blocked stream")
                return b""

        if actual_worker:
            proc.stdout = BlockedStream()
        readers = []
        workers = []

        def start_worker(process, cid, user, parent, temporary):
            if not actual_worker:
                return observer
            reader = Reader(payload(user=user, parent=parent))
            readers.append(reader)
            w = StalledStreamReconciler(
                reader,
                process,
                cid,
                user,
                parent,
                idle_seconds=0.001,
                poll_seconds=0.002,
                max_polls=1,
            )
            workers.append(w)
            w.start()
            return w

        def parse(data, state):
            if stale:
                state["_browserless_final_text"] = "obsolete revision"
            return [streamed], None

        c._parse_event = Mock(side_effect=parse)

        def read(cid):
            result = payload(user=captured["messages"][-1]["id"])
            if second_read_mutation:
                second_read_mutation(result)
            return result

        c._get_conversation_payload.side_effect = read
        with (
            patch.object(
                c, "_start_stalled_stream_reconciler", side_effect=start_worker
            ) as start,
            patch(
                "chatgpt_web_adapter.legacy_client_core.subprocess.Popen",
                return_value=proc,
            ) as launch,
        ):
            try:
                response = c.send(
                    "fixture",
                    conversation={
                        "conversation_id": "chat",
                        "parent_message_id": "parent",
                    },
                    verify_final_text=True,
                    reconcile_stalled_stream=True,
                    on_dispatch_identity=lambda i: events.append(("ack", i)),
                    on_token=tokens.append,
                    on_event=lambda e: events.append((e["type"], e)),
                )
            finally:
                launch.assert_called_once()
                self.assertFalse(c._reconcile_stalled_stream)
                if actual_worker:
                    self.assertEqual(len(workers), 1)
                    workers[0].thread.join(2)
                    self.assertFalse(workers[0].thread.is_alive())
                    self.assertTrue(workers[0].stop_event.is_set())
                    self.assertEqual(proc.count, 1)
                    self.assertEqual(len(readers[0].calls), 2)
                    self.assertTrue(all(m == "GET" for m, _, _ in readers[0].calls))
                else:
                    observer.stop.assert_called()
            start.assert_called_once_with(
                proc, "chat", captured["messages"][-1]["id"], "parent", False
            )
        self.assertEqual(
            response.submitted_user_message_id, captured["messages"][-1]["id"]
        )
        self.assertEqual(response.conversation.message_id, "final")
        self.assertEqual(response.text, "exact text\n")
        self.assertEqual(
            response.request.handoff_recovery_mode, "stalled_stream_canonical"
        )
        self.assertEqual(c._get_conversation_payload.call_count, 1)
        return tokens, events

    def test_real_core_reconciled_suffix_and_second_canonical_check(self):
        tokens, events = self.exercise_core(streamed="exact ", stale=True)
        self.assertEqual(tokens, ["exact ", "text\n"])
        self.assertIn("stream_canonical_reconciled", [k for k, _ in events])

    def test_real_core_divergence_no_false_suffix(self):
        tokens, events = self.exercise_core(streamed="wrong", stale=True)
        self.assertEqual(tokens, ["wrong"])
        self.assertFalse(
            next(e for k, e in events if k == "stream_canonical_reconciled")[
                "emitted_suffix"
            ]
        )

    def test_real_core_unconfirmed_nonzero_exit_stays_failure(self):
        with self.assertRaisesRegex(RequestError, "curl failed"):
            self.exercise_core(observer_result=False)

    def test_real_core_http_error_not_overridden(self):
        with self.assertRaisesRegex(RequestError, "backend status=500"):
            self.exercise_core(status=500)

    def test_real_core_blocked_stream_released_by_actual_observer(self):
        tokens, events = self.exercise_core(actual_worker=True)
        self.assertEqual(tokens, ["exact text\n"])
        self.assertIn("stream_canonical_reconciled", [k for k, _ in events])

    def test_real_core_rejects_parent_changed_after_observer(self):
        def change(p):
            p["mapping"]["parent-node"]["message"]["id"] = "other"

        with self.assertRaisesRegex(CanonicalTurnError, "reconciled_edge_changed"):
            self.exercise_core(second_read_mutation=change)

    def test_real_core_rejects_text_changed_after_observer(self):
        def change(p):
            final(p)["content"]["parts"] = ["changed"]

        with self.assertRaisesRegex(CanonicalTurnError, "reconciled_answer_changed"):
            self.exercise_core(second_read_mutation=change)

    def test_opt_in_missing_parent_rejected(self):
        with self.assertRaisesRegex(ValueError, "exact conversation and parent"):
            self.client.send(
                "fixture",
                conversation={"conversation_id": "chat"},
                verify_final_text=True,
                reconcile_stalled_stream=True,
            )

    def test_opt_in_prepared_edge_mismatch_before_post(self):
        p = dispatch.prepared()
        p["parent_message_id"] = "other"
        cb = Mock()
        with patch(
            "chatgpt_web_adapter.client.ChatGPTWebClient.send",
            side_effect=lambda prompt, **kw: kw["on_event"](
                {"type": "request_payload_prepared", "payload": p}
            ),
        ):
            with self.assertRaisesRegex(RequestError, "dispatch edge mismatch"):
                self.client.send(
                    "fixture",
                    conversation={
                        "conversation_id": "chat",
                        "parent_message_id": "parent",
                    },
                    verify_final_text=True,
                    reconcile_stalled_stream=True,
                    on_dispatch_identity=cb,
                )
        cb.assert_not_called()
