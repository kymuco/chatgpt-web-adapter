"""Bounded read-only recovery of an already-dispatched persistent text turn.

Adapted from the supplied CWA StalledStreamReconciler; canonical finality is
shared with the d1 verifier. No send, auth refresh, or server cancel here.
"""

from __future__ import annotations

import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .conversation_read_v2 import (
    _current_conversation_url,
    _timeout_like_response,
    normalize_conversation_payload,
)
from .exceptions import RequestError
from .response_integrity import CanonicalTurnError, canonical_turn_text


@dataclass(frozen=True)
class ReconciledAnswer:
    message_id: str
    text: str


class _DispatchPrefixMissing(ValueError):
    """The page lacks an ancestor needed to prove the dispatched edge."""


def confirmed_answer(
    payload: Any, *, conversation_id: str, user_message_id: str, parent_message_id: str
) -> ReconciledAnswer:
    """Resolve current assistant only after checking the exact dispatched edge."""
    if not all(
        isinstance(x, str) and x.strip() == x and x
        for x in (conversation_id, user_message_id, parent_message_id)
    ):
        raise ValueError("missing dispatch identity")
    if user_message_id == parent_message_id or not isinstance(payload, dict):
        raise ValueError("invalid dispatch identity or payload")
    for key in ("conversation_id", "id"):
        if (
            key in payload
            and payload[key] is not None
            and payload[key] != conversation_id
        ):
            raise ValueError("conversation identity mismatch")
    mapping = payload.get("mapping")
    current = payload.get("current_node")
    if not isinstance(mapping, dict) or not isinstance(current, str):
        raise ValueError("invalid canonical branch")
    node = mapping.get(current)
    message = node.get("message") if isinstance(node, dict) else None
    final_id = message.get("id") if isinstance(message, dict) else None
    # Do not select a globally latest assistant or trust a stream status flag.
    text = canonical_turn_text(
        payload,
        conversation_id=conversation_id,
        user_id=user_message_id,
        message_id=final_id,
    )
    seen_nodes = set()
    seen_ids = set()
    while isinstance(current, str) and current not in seen_nodes:
        seen_nodes.add(current)
        node = mapping.get(current)
        if not isinstance(node, dict):
            break
        message = node.get("message")
        if isinstance(message, dict):
            mid = message.get("id")
            if not isinstance(mid, str) or not mid or mid in seen_ids:
                raise ValueError("invalid or repeated branch message identity")
            seen_ids.add(mid)
            if mid == user_message_id:
                parent_key = node.get("parent")
                parent = (
                    mapping.get(parent_key) if isinstance(parent_key, str) else None
                )
                previous = parent.get("message") if isinstance(parent, dict) else None
                if parent_key in seen_nodes or parent_message_id in seen_ids:
                    raise ValueError("dispatch parent cycle or duplicate")
                if parent is None and (
                    parent_key is None or isinstance(parent_key, str)
                ):
                    raise _DispatchPrefixMissing("dispatch parent unavailable")
                if (
                    not isinstance(previous, dict)
                    or previous.get("id") != parent_message_id
                ):
                    raise ValueError("dispatch parent mismatch")
                return ReconciledAnswer(final_id, text)
        current = node.get("parent")
    raise ValueError("dispatch user missing")


def _edge_snapshot(
    payload: dict[str, Any],
    *,
    conversation_id: str,
    user_message_id: str,
    parent_message_id: str,
) -> list[dict]:
    """Return observed messages on the current edge, rejecting contradictions.

    The list ends at the exact parent or at a missing prefix. It is used only
    after strict finality was checked (or specifically lacked an ancestor).
    Widening must preserve this entire suffix, not replace a contradictory page.
    """
    for key in ("conversation_id", "id"):
        if (
            key in payload
            and payload[key] is not None
            and payload[key] != conversation_id
        ):
            raise ValueError("conversation identity mismatch")
    mapping = payload.get("mapping")
    current = payload.get("current_node")
    if (
        not isinstance(mapping, dict)
        or not isinstance(current, str)
        or current not in mapping
    ):
        raise ValueError("invalid current branch")
    nodes, ids, messages = set(), set(), []
    expect_parent = False
    while current is not None:
        if not isinstance(current, str) or current in nodes:
            raise ValueError("invalid branch link or cycle")
        if current not in mapping:
            break
        nodes.add(current)
        node = mapping[current]
        if not isinstance(node, dict):
            raise ValueError("invalid branch node")
        message = node.get("message")
        if not isinstance(message, dict):
            # A structural root is not evidence of the required parent. Do not
            # use it as a missing-page signal when a real node is present.
            raise ValueError("missing branch message")
        mid = message.get("id")
        if not isinstance(mid, str) or not mid or mid in ids:
            raise ValueError("invalid or repeated branch message identity")
        ids.add(mid)
        messages.append(deepcopy(message))
        if expect_parent:
            if mid != parent_message_id:
                raise ValueError("dispatch parent mismatch")
            return messages
        author = message.get("author")
        if isinstance(author, dict) and author.get("role") == "user":
            if mid != user_message_id:
                raise ValueError("different user on current branch")
            expect_parent = True
        elif mid == user_message_id or mid == parent_message_id:
            raise ValueError("dispatch identity has wrong branch position or role")
        current = node.get("parent")
    return messages


class StalledStreamReconciler:
    """Observe independently; stop only the local transport on proven finality.

    Poll budget is per send, not reset by traffic. Cancellation prevents any
    late read from committing a result or terminating the writer. A pending
    read can finish within the independent reader's timeout after stop().
    """

    def __init__(
        self,
        reader: Any,
        process: Any,
        conversation_id: str,
        user_message_id: str,
        parent_message_id: str,
        *,
        idle_seconds: float = 10,
        poll_seconds: float = 3,
        max_polls: int = 20,
    ) -> None:
        if (
            idle_seconds <= 0
            or poll_seconds <= 0
            or type(max_polls) is not int
            or max_polls < 1
        ):
            raise ValueError("invalid observation limits")
        self.reader = reader
        self.process = process
        self.conversation_id = conversation_id
        self.user_message_id = user_message_id
        self.parent_message_id = parent_message_id
        self.idle_seconds = idle_seconds
        self.poll_seconds = poll_seconds
        self.max_polls = max_polls
        self._last_activity = time.monotonic()
        self._epoch = 0
        self._lock = threading.Lock()
        self.stop_event = threading.Event()
        self.result: ReconciledAnswer | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def activity(self) -> None:
        with self._lock:
            self._last_activity = time.monotonic()
            self._epoch += 1

    def stop(self) -> None:
        with self._lock:
            self.stop_event.set()

    def _read_confirmed_answer(self) -> ReconciledAnswer | None:
        cid = quote(self.conversation_id, safe="")
        headers = self.reader._build_headers(
            {
                "accept": "application/json",
                "referer": f"https://chatgpt.com/c/{cid}",
            }
        )
        if self.stop_event.is_set():
            return None
        status, data = self.reader._json_request(
            "GET",
            f"https://chatgpt.com/backend-api/conversation/{cid}/stream_status",
            None,
            headers,
        )
        if (
            status != 200
            or not isinstance(data, dict)
            or data.get("status") != "COMPLETE"
            or self.stop_event.is_set()
        ):
            return None
        return self._read_current_branch(headers)

    def _read_current_branch(self, headers: dict[str, str]) -> ReconciledAnswer | None:
        """Bounded GET hints; widen only for a missing prefix or transient timeout."""
        cid = quote(self.conversation_id, safe="")
        previous = []
        identity = dict(
            conversation_id=self.conversation_id,
            user_message_id=self.user_message_id,
            parent_message_id=self.parent_message_id,
        )
        for hint in (5, 10, 20):
            if self.stop_event.is_set():
                return None
            url = _current_conversation_url(
                "https://chatgpt.com/backend-api/conversations",
                self.conversation_id,
                num_turns=hint,
            )
            try:
                status, data = self.reader._json_request("GET", url, None, headers)
            except RequestError as exc:
                if exc.status_code in (401, 403, 429):
                    return None
                if exc.request_stage == "transport_timeout":
                    continue
                raise
            if self.stop_event.is_set():
                return None
            legacy = status == 404
            if legacy:
                # A single explicit GET, not the general reader (which may
                # paginate or retry). A fallback never starts another hint.
                status, data = self.reader._json_request(
                    "GET",
                    f"https://chatgpt.com/backend-api/conversation/{cid}",
                    None,
                    headers,
                )
            if self.stop_event.is_set():
                return None
            if not legacy and (
                status in (502, 503) or _timeout_like_response(status, data)
            ):
                continue
            if status != 200 or not isinstance(data, dict):
                return None
            payload = normalize_conversation_payload(data)
            try:
                answer = confirmed_answer(payload, **identity)
            except CanonicalTurnError as exc:
                if exc.reason != "user_ancestor_missing":
                    return None
                answer = None
            except _DispatchPrefixMissing:
                answer = None
            except ValueError:
                return None
            if answer is not None and not previous:
                return answer
            # A bigger hint may reveal a missing ancestor, but must not
            # replace the already observed messages or a known wrong edge.
            try:
                snapshot = _edge_snapshot(payload, **identity)
            except ValueError:
                return None
            if snapshot[: len(previous)] != previous:
                return None
            if answer is not None:
                return answer
            page_info = data.get("page_info")
            if (
                legacy
                or not isinstance(page_info, dict)
                or page_info.get("has_previous_page") is not True
            ):
                return None
            previous = snapshot
        return None

    def _run(self) -> None:
        polls = 0
        while polls < self.max_polls and not self.stop_event.wait(self.poll_seconds):
            with self._lock:
                if self.stop_event.is_set() or self.process.poll() is not None:
                    return
                if time.monotonic() - self._last_activity < self.idle_seconds:
                    continue
                epoch = self._epoch
            polls += 1
            try:
                answer = self._read_confirmed_answer()
            except Exception:
                # Read failures do not modify or retry the dispatched write.
                continue
            if answer is None:
                continue
            with self._lock:
                if self.stop_event.is_set() or self.process.poll() is not None:
                    return
                if epoch != self._epoch:
                    continue
                try:
                    self.process.terminate()
                except OSError:
                    return
                self.result = answer
                self.stop_event.set()
                return
