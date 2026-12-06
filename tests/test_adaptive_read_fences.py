"""Additional read-only widening security and compatibility fixtures."""

from copy import deepcopy
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from test_stalled_stream_reconciliation import Process, final, payload

from chatgpt_web_adapter.direct_stream_reconciliation import StalledStreamReconciler
from chatgpt_web_adapter.exceptions import RequestError


def short(*, user_present=True):
    p = payload()
    del p["mapping"]["parent-node"]
    if not user_present:
        del p["mapping"]["user-node"]
    p["page_info"] = {"has_previous_page": True}
    return p


class Reader:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
        self.worker = None

    def _json_request(self, method, url, body, headers):
        assert method == "GET" and body is None
        hint = parse_qs(urlsplit(url).query).get("num_turns", ["legacy"])[0]
        self.calls.append(hint)
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result(self)
        return result


class AdaptiveReadTests(TestCase):
    def exercise(self, responses):
        reader = Reader(responses)
        w = StalledStreamReconciler(reader, Process(), "chat", "user", "parent")
        reader.worker = w
        result = w._read_current_branch({})
        return result, reader.calls

    def test_visible_user_missing_parent_widens(self):
        result, calls = self.exercise([(200, short()), (200, payload())])
        self.assertEqual(calls, ["5", "10"])
        self.assertEqual(result.text, "exact text\n")

    def test_missing_user_and_parent_widen(self):
        result, calls = self.exercise(
            [(200, short(user_present=False)), (200, short()), (200, payload())]
        )
        self.assertEqual(calls, ["5", "10", "20"])
        self.assertEqual(result.message_id, "final")

    def test_flat_page_missing_parent(self):
        full = payload()
        flat = {
            "conversation_id": "chat",
            "current_node": "final",
            "messages": [
                full["mapping"][k]["message"]
                for k in ("parent-node", "user-node", "final-node")
            ],
        }
        page = deepcopy(flat)
        page["messages"] = page["messages"][1:]
        page["page_info"] = {"has_previous_page": True}
        result, calls = self.exercise([(200, page), (200, flat)])
        self.assertEqual(calls, ["5", "10"])
        self.assertIsNotNone(result)

    def test_missing_parent_without_explicit_previous_page_fails(self):
        for info in (None, {}, {"has_previous_page": False}, {"has_previous_page": 1}):
            with self.subTest(info=info):
                p = short()
                p["page_info"] = info
                self.assertEqual(self.exercise([(200, p)]), (None, ["5"]))

    def test_wrong_parent_or_user_never_widens(self):
        for p in (payload(parent="wrong"), payload(user="wrong")):
            with self.subTest(p=p):
                p["page_info"] = {"has_previous_page": True}
                self.assertEqual(self.exercise([(200, p)]), (None, ["5"]))

    def test_invalid_finality_never_widens_even_if_parent_missing(self):
        for fields in (
            {"end_turn": False},
            {"finish_reason": "length"},
            {"channel": "analysis"},
        ):
            with self.subTest(fields=fields):
                p = short()
                final(p).update(fields)
                self.assertEqual(self.exercise([(200, p)]), (None, ["5"]))

    def test_changed_observed_message_rejected(self):
        for change in ("text", "id", "user"):
            with self.subTest(change=change):
                p = payload()
                if change == "text":
                    final(p)["content"]["parts"] = ["other"]
                elif change == "id":
                    final(p)["id"] = "other"
                else:
                    p["mapping"]["user-node"]["message"]["content"] = {
                        "parts": ["other"]
                    }
                self.assertEqual(
                    self.exercise([(200, short()), (200, p)]), (None, ["5", "10"])
                )

    def test_later_read_cannot_shrink_previous_prefix(self):
        self.assertEqual(
            self.exercise([(200, short()), (200, short(user_present=False))]),
            (None, ["5", "10"]),
        )

    def test_wrong_conversation_never_widens(self):
        p = short()
        p["id"] = "wrong"
        self.assertEqual(self.exercise([(200, p)]), (None, ["5"]))

    def test_all_missing_prefix_bounded(self):
        self.assertEqual(self.exercise([(200, short())] * 3), (None, ["5", "10", "20"]))

    def test_transient_http_statuses_widen(self):
        for error in (
            (408, None),
            (504, None),
            (502, None),
            (503, None),
            (500, {"detail": "timed out"}),
        ):
            with self.subTest(error=error):
                result, calls = self.exercise([error, (200, payload())])
                self.assertEqual(calls, ["5", "10"])
                self.assertIsNotNone(result)

    def test_permanent_http_status_does_not_widen(self):
        for status in (400, 401, 403, 429, 500):
            with self.subTest(status=status):
                self.assertEqual(self.exercise([(status, None)]), (None, ["5"]))

    def test_timeout_exception_with_auth_status_no_cascade(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.assertEqual(
                    self.exercise(
                        [
                            RequestError(
                                "fixture",
                                status_code=status,
                                request_stage="transport_timeout",
                            )
                        ]
                    ),
                    (None, ["5"]),
                )

    def test_legacy_fallback_preserves_previous_suffix(self):
        result, calls = self.exercise([(200, short()), (404, None), (200, payload())])
        self.assertIsNotNone(result)
        self.assertEqual(calls, ["5", "10", "legacy"])
        changed = payload()
        final(changed)["content"]["parts"] = ["other"]
        self.assertEqual(
            self.exercise([(200, short()), (404, None), (200, changed)]),
            (None, ["5", "10", "legacy"]),
        )

    def test_stop_during_first_page_prevents_widen(self):
        def stop(reader):
            reader.worker.stop()
            return 200, short()

        self.assertEqual(self.exercise([stop]), (None, ["5"]))

    def test_bad_branch_cycle_cannot_trigger_widen(self):
        p = short(user_present=False)
        p["mapping"]["final-node"]["parent"] = "final-node"
        self.assertEqual(self.exercise([(200, p)]), (None, ["5"]))
