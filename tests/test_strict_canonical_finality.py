"""Offline acceptance of exact canonical finality; no actual client or I/O."""

from contextlib import nullcontext
from copy import deepcopy
from threading import RLock
from unittest import TestCase, main
from unittest.mock import Mock, patch

from chatgpt_web_adapter.browserless_http import BrowserlessHTTPClient
from chatgpt_web_adapter.client import ChatGPTWebClient
from chatgpt_web_adapter.response_integrity import (
    CanonicalTurnError,
    canonical_turn_text,
    verify_canonical_turn,
)
from chatgpt_web_adapter.types import ChatConversation, ChatResponse


IDS = dict(conversation_id="chat", user_id="user", message_id="final")


def payload():
    return {
        "conversation_id": "chat",
        "current_node": "final-node",
        "mapping": {
            "user-node": {
                "parent": None,
                "message": {"id": "user", "author": {"role": "user"}},
            },
            "final-node": {
                "parent": "user-node",
                "message": {
                    "id": "final",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "channel": "final",
                    "status": "finished_successfully",
                    "end_turn": True,
                    "metadata": {"finish_details": {"type": "stop"}},
                    "content": {"content_type": "text", "parts": ["exact ", "text\n"]},
                },
            },
        },
    }


def final(p):
    return p["mapping"]["final-node"]["message"]


class CanonicalTests(TestCase):
    def test_exact_text_preserved(self):
        self.assertEqual(canonical_turn_text(payload(), **IDS), "exact text\n")

    def test_stop_sources(self):
        for where in ("metadata", "message"):
            with self.subTest(where=where):
                p = payload()
                m = final(p)
                m["metadata"] = {}
                (m["metadata"] if where == "metadata" else m)["finish_reason"] = "stop"
                self.assertEqual(canonical_turn_text(p, **IDS), "exact text\n")

    def test_bad_finish_reasons(self):
        for reason in (
            "length",
            "content_filter",
            "tool_calls",
            "error",
            "STOP",
            "",
            None,
            1,
        ):
            with self.subTest(reason=reason):
                p = payload()
                final(p)["metadata"]["finish_details"]["type"] = reason
                with self.assertRaises(CanonicalTurnError):
                    canonical_turn_text(p, **IDS)

    def test_missing_reason(self):
        p = payload()
        final(p)["metadata"] = {}
        with self.assertRaises(CanonicalTurnError):
            canonical_turn_text(p, **IDS)

    def test_conflicting_reasons(self):
        for where in ("metadata", "message"):
            with self.subTest(where=where):
                p = payload()
                m = final(p)
                (m["metadata"] if where == "metadata" else m)["finish_reason"] = (
                    "length"
                )
                with self.assertRaises(CanonicalTurnError):
                    canonical_turn_text(p, **IDS)

    def test_invalid_finish_details(self):
        p = payload()
        final(p)["metadata"] = {"finish_details": "stop", "finish_reason": "stop"}
        with self.assertRaises(CanonicalTurnError):
            canonical_turn_text(p, **IDS)

    def test_end_turn_must_be_true(self):
        for flag in (False, None, 1, "true"):
            with self.subTest(flag=flag):
                p = payload()
                final(p)["end_turn"] = flag
                with self.assertRaises(CanonicalTurnError):
                    canonical_turn_text(p, **IDS)
        p = payload()
        del final(p)["end_turn"]
        with self.assertRaises(CanonicalTurnError):
            canonical_turn_text(p, **IDS)

    def test_empty_final_rejected_even_after_visible_segment(self):
        for parts in ([], [""], [" \n\t"], ["", " "]):
            with self.subTest(parts=parts):
                p = payload()
                m = final(p)
                m["content"]["parts"] = parts
                prior = deepcopy(m)
                prior.update(id="earlier", end_turn=False)
                prior["content"]["parts"] = ["earlier valid text"]
                p["mapping"]["earlier-node"] = {"parent": "user-node", "message": prior}
                p["mapping"]["final-node"]["parent"] = "earlier-node"
                with self.assertRaises(CanonicalTurnError):
                    canonical_turn_text(p, **IDS)

    def test_multiple_visible_segments_preserved(self):
        p = payload()
        prior = deepcopy(final(p))
        prior.update(id="earlier", end_turn=False)
        prior["metadata"] = {}
        prior["content"]["parts"] = ["first "]
        p["mapping"]["earlier-node"] = {"parent": "user-node", "message": prior}
        p["mapping"]["final-node"]["parent"] = "earlier-node"
        self.assertEqual(canonical_turn_text(p, **IDS), "first exact text\n")

    def test_identity_and_visibility_fences(self):
        for updates in (
            {"id": "other"},
            {"recipient": "tool"},
            {"channel": "analysis"},
        ):
            with self.subTest(updates=updates):
                p = payload()
                final(p).update(updates)
                with self.assertRaises(CanonicalTurnError):
                    canonical_turn_text(p, **IDS)
        p = payload()
        p["mapping"]["user-node"]["message"]["id"] = "other"
        with self.assertRaises(CanonicalTurnError):
            canonical_turn_text(p, **IDS)

    def test_running_and_approval_fail(self):
        for updates in ({"async_status": "running"}, {"pending_approval": True}):
            p = payload()
            p.update(updates)
            with self.assertRaises(CanonicalTurnError):
                canonical_turn_text(p, **IDS)

    def test_truncation_not_retried(self):
        p = payload()
        final(p)["metadata"]["finish_details"]["type"] = "length"
        read = Mock(return_value=p)
        with self.assertRaises(CanonicalTurnError):
            verify_canonical_turn(read, **IDS)
        read.assert_called_once_with("chat")

    def test_incomplete_end_turn_bounded_read_recovery(self):
        p = payload()
        final(p)["end_turn"] = False
        read = Mock(side_effect=[p, payload()])
        with patch("chatgpt_web_adapter.response_integrity.time.sleep") as sleep:
            self.assertEqual(verify_canonical_turn(read, **IDS), "exact text\n")
        self.assertEqual(read.call_count, 2)
        sleep.assert_called_once_with(0.25)

    def test_incomplete_end_turn_never_more_than_three_reads(self):
        p = payload()
        final(p)["end_turn"] = False
        read = Mock(return_value=p)
        with patch("chatgpt_web_adapter.response_integrity.time.sleep") as sleep:
            with self.assertRaises(CanonicalTurnError):
                verify_canonical_turn(read, **IDS)
        self.assertEqual(read.call_count, 3)
        self.assertEqual(sleep.call_count, 2)


class SendTests(TestCase):
    def invoke(
        self, *, stream_text, observed, verify=True, temporary=False, expect_error=False
    ):
        client = object.__new__(BrowserlessHTTPClient)
        client._browserless_lock = RLock()
        client._browserless_sending = False
        client.set_sentinel_bundle_provider = Mock()
        client._get_conversation_payload = Mock(return_value=observed)
        response = ChatResponse(
            text=stream_text,
            conversation=ChatConversation(conversation_id="chat", message_id="final"),
            submitted_user_message_id="user",
        )
        with (
            patch(
                "chatgpt_web_adapter.browserless_http.bootstrap_web_session",
                return_value=True,
            ) as boot,
            patch(
                "chatgpt_web_adapter.browserless_http.suppress_web_session_debug_trace",
                nullcontext,
            ),
            patch.object(ChatGPTWebClient, "send", return_value=response) as send,
        ):
            if expect_error:
                with self.assertRaises(CanonicalTurnError):
                    client.send(
                        "fixture", verify_final_text=verify, temporary=temporary
                    )
                result = None
            else:
                result = client.send(
                    "fixture", verify_final_text=verify, temporary=temporary
                )
            send.assert_called_once()
            boot.assert_called_once()
        self.assertFalse(client._browserless_sending)
        client.set_sentinel_bundle_provider.assert_called_with(None)
        self.assertEqual(client._get_conversation_payload.call_count, int(verify))
        return result

    def test_empty_sse_still_requires_readback(self):
        self.assertEqual(
            self.invoke(stream_text="", observed=payload()).text, "exact text\n"
        )

    def test_empty_sse_and_empty_canonical_rejected(self):
        p = payload()
        final(p)["content"]["parts"] = []
        self.invoke(stream_text="", observed=p, expect_error=True)

    def test_nonempty_sse_and_truncation_rejected(self):
        p = payload()
        final(p)["metadata"]["finish_details"]["type"] = "length"
        self.invoke(stream_text="partial", observed=p, expect_error=True)

    def test_nonverified_temporary_unchanged(self):
        self.assertEqual(
            self.invoke(
                stream_text="sse", observed=None, verify=False, temporary=True
            ).text,
            "sse",
        )


if __name__ == "__main__":
    main()
