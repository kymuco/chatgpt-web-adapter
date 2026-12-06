"""Offline contract and real pre-POST control-flow tests; no client auth or network."""

import json
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch

from chatgpt_web_adapter.browserless_http import BrowserlessHTTPClient
from chatgpt_web_adapter.client import ChatGPTWebClient
from chatgpt_web_adapter.exceptions import RequestError
from chatgpt_web_adapter.types import ChatConversation, ChatResponse


def prepared(temporary=False, fresh=False):
    p = {
        "parent_message_id": "parent",
        "messages": [
            {
                "id": "user",
                "author": {"role": "user"},
                "content": {"parts": ["private prompt"]},
            }
        ],
    }
    if not fresh:
        p["conversation_id"] = "chat"
    if temporary:
        p["history_and_training_disabled"] = True
    return p


def response(user="user", chat="chat"):
    return ChatResponse(
        text="answer",
        submitted_user_message_id=user,
        conversation=ChatConversation(conversation_id=chat, message_id="assistant"),
    )


class DispatchTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.client = object.__new__(BrowserlessHTTPClient)
        self.client._browserless_lock = RLock()
        self.client._browserless_sending = False
        self.client.set_sentinel_bundle_provider = Mock()
        self.boot = self.stack.enter_context(
            patch(
                "chatgpt_web_adapter.browserless_http.bootstrap_web_session",
                return_value=True,
            )
        )
        self.stack.enter_context(
            patch(
                "chatgpt_web_adapter.browserless_http.suppress_web_session_debug_trace",
                nullcontext,
            )
        )

    def run_events(self, events, result=None, **kwargs):
        def underlying(_self, prompt, **options):
            for event in events:
                options["on_event"](event)
            return result if result is not None else response()

        with patch.object(ChatGPTWebClient, "send", underlying):
            try:
                return self.client.send("private prompt", **kwargs)
            finally:
                self.assertFalse(self.client._browserless_sending)
                self.client.set_sentinel_bundle_provider.assert_called_with(None)

    @staticmethod
    def events(p):
        return [
            {"type": "request_payload_prepared", "payload": p},
            {"type": "stream_started"},
        ]

    def test_exact_supervisor_callback_contract_and_order(self):
        order = []
        self.run_events(
            self.events(prepared()),
            on_dispatch_identity=lambda i: order.append(i),
            on_event=lambda e: order.append(e["type"]),
        )
        self.assertEqual(
            order,
            [
                {
                    "conversation_id": "chat",
                    "parent_message_id": "parent",
                    "user_message_id": "user",
                    "temporary": False,
                },
                "request_payload_prepared",
                "stream_started",
            ],
        )
        self.assertNotIn("private prompt", repr(order))

    def test_fresh_persistent_and_temporary(self):
        for temporary in (False, True):
            with self.subTest(temporary=temporary):
                callback = Mock(return_value=None)
                self.run_events(
                    self.events(prepared(temporary=temporary, fresh=True)),
                    temporary=temporary,
                    on_dispatch_identity=callback,
                )
                callback.assert_called_once_with(
                    {
                        "conversation_id": None,
                        "parent_message_id": "parent",
                        "user_message_id": "user",
                        "temporary": temporary,
                    }
                )

    def test_callback_argument_mutation_does_not_change_binding(self):
        def change(i):
            i["user_message_id"] = "other"

        self.assertEqual(
            self.run_events(self.events(prepared()), on_dispatch_identity=change).text,
            "answer",
        )

    def test_missing_event_before_stream(self):
        with self.assertRaisesRegex(RequestError, "not acknowledged"):
            self.run_events(
                [{"type": "stream_started"}], on_dispatch_identity=lambda _: None
            )

    def test_missing_event_on_return(self):
        with self.assertRaisesRegex(RequestError, "event missing"):
            self.run_events([], on_dispatch_identity=lambda _: None)

    def test_duplicate_identity_rejected(self):
        e = self.events(prepared())
        callback = Mock(return_value=None)
        with self.assertRaisesRegex(RequestError, "duplicate"):
            self.run_events([e[0], e[0], e[1]], on_dispatch_identity=callback)
        callback.assert_called_once()

    def test_malformed_payloads_fail_before_callback(self):
        bad = [None, {}, {"messages": []}]
        for field, value in (
            ("parent_message_id", None),
            ("parent_message_id", "user"),
            ("conversation_id", " "),
            ("conversation_id", None),
            ("history_and_training_disabled", True),
        ):
            p = prepared()
            p[field] = value
            bad.append(p)
        for value in (None, "", " user", 1):
            p = prepared()
            p["messages"][0]["id"] = value
            bad.append(p)
        p = prepared()
        p["messages"].append(deepcopy(p["messages"][0]))
        bad.append(p)
        p = prepared()
        p["messages"].append({"author": {"role": "system"}, "id": "s"})
        bad.append(p)
        for p in bad:
            with self.subTest(p=p):
                cb = Mock(return_value=None)
                with self.assertRaises(RequestError):
                    self.run_events(self.events(p), on_dispatch_identity=cb)
                cb.assert_not_called()

    def test_missing_temporary_flag(self):
        with self.assertRaisesRegex(RequestError, "temporary flag"):
            self.run_events(
                self.events(prepared(fresh=True)),
                temporary=True,
                on_dispatch_identity=lambda _: None,
            )

    def test_callback_exception_propagates(self):
        cb = Mock(side_effect=OSError("fixture journal failed"))
        downstream = Mock()
        with self.assertRaisesRegex(OSError, "journal failed"):
            self.run_events(
                self.events(prepared()), on_dispatch_identity=cb, on_event=downstream
            )
        downstream.assert_not_called()

    def test_non_none_ack_is_rejected(self):
        for value in (False, True, "ack", object()):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(RequestError, "return None"),
            ):
                self.run_events(
                    self.events(prepared()), on_dispatch_identity=lambda _: value
                )

    def test_invalid_callback_rejected_before_bootstrap(self):
        with self.assertRaises(TypeError):
            self.client.send("fixture", on_dispatch_identity=1)
        self.boot.assert_not_called()

    def test_response_user_and_conversation_binding(self):
        for r in (response(user="other"), response(user=None), response(chat="other")):
            with (
                self.subTest(r=r),
                self.assertRaisesRegex(RequestError, "differs from dispatch"),
            ):
                self.run_events(
                    self.events(prepared()),
                    result=r,
                    on_dispatch_identity=lambda _: None,
                )

    def test_optional_callback_legacy_behavior(self):
        self.assertEqual(
            self.run_events(
                [{"type": "stream_started"}], result=response(user=None)
            ).text,
            "answer",
        )

    def test_canonical_check_retained_after_dispatch(self):
        with patch(
            "chatgpt_web_adapter.browserless_http.verify_canonical_turn",
            return_value="canonical",
        ) as verify:
            self.client._get_conversation_payload = Mock()
            r = self.run_events(
                self.events(prepared()),
                on_dispatch_identity=lambda _: None,
                verify_final_text=True,
            )
            self.assertEqual(r.text, "canonical")
            verify.assert_called_once_with(
                self.client._get_conversation_payload,
                conversation_id="chat",
                user_id="user",
                message_id="assistant",
            )

    def core_harness(self):
        # Exercise actual wrapped legacy send, not a mocked send implementation.
        c = self.client
        c.auth = SimpleNamespace(turnstile_token=None)
        c._get_ready_requirements = Mock(return_value=({"token": "fixture"}, None))
        c._build_headers = Mock(return_value={"accept": "text/event-stream"})
        c._build_curl_command = Mock(return_value=["fixture-no-process"])
        c._write_debug_trace = Mock()
        c._cleanup_process = Mock()
        c._sanitize_headers_mapping = Mock(return_value={})
        c._sanitize_header_lines = Mock(return_value={})
        c._trace_text_repr = Mock(return_value="fixture")
        c._sentinel_bundle_provider = None
        c._sentinel_challenge_provider = None
        self.stack.enter_context(
            patch(
                "chatgpt_web_adapter.sentinel_bundle.prepared_send_active",
                return_value=False,
            )
        )
        return c

    def test_real_core_fence_blocks_popen_on_ack_error(self):
        c = self.core_harness()
        cb = Mock(side_effect=OSError("disk failed"))
        with patch("chatgpt_web_adapter.legacy_client_core.subprocess.Popen") as launch:
            with self.assertRaisesRegex(OSError, "disk failed"):
                c.send(
                    "fixture",
                    conversation={
                        "conversation_id": "chat",
                        "parent_message_id": "parent",
                    },
                    on_dispatch_identity=cb,
                )
            launch.assert_not_called()
            c._build_curl_command.assert_not_called()
        cb.assert_called_once()
        self.assertFalse(c._browserless_sending)

    def test_real_core_exact_payload_ack_precedes_popen(self):
        c = self.core_harness()
        seen = []

        class StopAtBoundary(Exception):
            pass

        def build(method, url, headers, header_path, body_path, **kwargs):
            seen.append(
                ("payload", json.loads(Path(body_path).read_text(encoding="utf-8")))
            )
            return ["fixture-no-process"]

        c._build_curl_command.side_effect = build

        def launch(*args, **kwargs):
            seen.append(("launch", None))
            raise StopAtBoundary()

        with patch(
            "chatgpt_web_adapter.legacy_client_core.subprocess.Popen",
            side_effect=launch,
        ) as mock_launch:
            with self.assertRaises(StopAtBoundary):
                c.send(
                    "fixture",
                    conversation={
                        "conversation_id": "chat",
                        "parent_message_id": "parent",
                    },
                    on_dispatch_identity=lambda i: seen.append(("ack", i)),
                )
        self.assertEqual([key for key, _ in seen], ["ack", "payload", "launch"])
        identity, p = seen[0][1], seen[1][1]
        self.assertEqual(
            identity,
            {
                "conversation_id": p["conversation_id"],
                "parent_message_id": p["parent_message_id"],
                "user_message_id": p["messages"][-1]["id"],
                "temporary": False,
            },
        )
        mock_launch.assert_called_once()
        self.assertFalse(c._browserless_sending)

    def test_real_prepared_turn_fence_blocks_popen(self):
        c = self.core_harness()
        c.start_sentinel_bundle_refill = Mock()
        prepared_result = SimpleNamespace(
            status_ok=True,
            conduit_token_present=True,
            conduit_token="fixture",
            status_code=200,
        )
        with (
            patch(
                "chatgpt_web_adapter.sentinel_bundle.prepared_send_active",
                return_value=True,
            ),
            patch(
                "chatgpt_web_adapter.conversation_prepare.prepare_text_turn",
                return_value=(prepared_result, {}),
            ) as prep,
            patch("chatgpt_web_adapter.legacy_client_core.subprocess.Popen") as launch,
        ):
            cb = Mock(side_effect=OSError("journal unavailable"))
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                c.send("fixture", temporary=True, on_dispatch_identity=cb)
            launch.assert_not_called()
            c.start_sentinel_bundle_refill.assert_not_called()
            c._build_curl_command.assert_not_called()
            prep.assert_called_once()
        identity = cb.call_args.args[0]
        self.assertEqual(identity["parent_message_id"], "client-created-root")
        self.assertEqual(
            identity["user_message_id"],
            prep.call_args.kwargs["partial_query_message_id"],
        )
        self.assertIsNone(identity["conversation_id"])
        self.assertIs(identity["temporary"], True)

    def test_real_core_non_none_callback_result_blocks_popen(self):
        c = self.core_harness()
        with patch("chatgpt_web_adapter.legacy_client_core.subprocess.Popen") as launch:
            with self.assertRaisesRegex(RequestError, "return None"):
                c.send("fixture", on_dispatch_identity=lambda _: False)
            launch.assert_not_called()
            c._build_curl_command.assert_not_called()


if __name__ == "__main__":
    main()
